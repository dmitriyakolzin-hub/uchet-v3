"""Сопоставление поставщиков (docs/TZ.md, раздел 37, «Детали 29.5»): один и тот же поставщик в приходных накладных
и в оплатах (выписки, реестр накладных «ПОСТАВЩИКИ») может быть заведён разными контрагентами — «Мельник» и
«ООО Мельник-Юг». Выгрузка в Excel двух списков и листа для сопоставления с подсказкой похожего названия.
"""

import datetime as dt
import io
from dataclasses import dataclass, field
from decimal import Decimal
from difflib import SequenceMatcher

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Account, Counterparty, Operation, Posting, PurchaseReceipt, SupplierInvoice
from app.services.suppliers import _norm

ZERO = Decimal("0")
MONEY_ROOTS = ("50", "51", "52", "55")
SUPPLIER_ROOT = "60"
SUGGEST_MIN = 0.6  # подсказка — от 60 % похожести названия
MONEY_FORMAT = "#,##0.00"


def _under(code: str, roots: tuple[str, ...]) -> bool:
    return any(code == r or code.startswith(r + ".") for r in roots)


@dataclass
class Supplier:
    id: int
    name: str
    inn: str
    receipts: int = 0
    receipts_amount: Decimal = ZERO
    first_receipt: dt.date | None = None
    last_receipt: dt.date | None = None
    payments: int = 0
    paid: Decimal = ZERO
    last_payment: dt.date | None = None
    invoices: int = 0  # в реестре «ПОСТАВЩИКИ» (не из приходных накладных)
    invoices_amount: Decimal = ZERO
    suggestions: list[tuple["Supplier", float]] = field(default_factory=list)


@dataclass
class MatchLists:
    receipts: list[Supplier]  # поставщики из приходных накладных
    payments: list[Supplier]  # поставщики из оплат и реестра накладных
    unmatched: list[Supplier]  # из накладных, по которым нет ни оплат, ни реестра


def collect(db: Session, organization_id: int, legal_entity_id: int | None = None) -> MatchLists:
    by_id: dict[int, Supplier] = {}

    def get(cp_id: int) -> Supplier:
        if cp_id not in by_id:
            by_id[cp_id] = Supplier(cp_id, "", "")
        return by_id[cp_id]

    # приходные накладные
    q = (select(PurchaseReceipt.counterparty_id, func.count(), func.coalesce(func.sum(PurchaseReceipt.amount), 0),
                func.min(PurchaseReceipt.doc_date), func.max(PurchaseReceipt.doc_date))
         .where(PurchaseReceipt.organization_id == organization_id).group_by(PurchaseReceipt.counterparty_id))
    if legal_entity_id:
        q = q.where(PurchaseReceipt.legal_entity_id == legal_entity_id)
    for cp_id, count, amount, first, last in db.execute(q):
        s = get(cp_id)
        s.receipts, s.receipts_amount, s.first_receipt, s.last_receipt = count, amount, first, last

    # оплаты: Дт 60.* [контрагент] — Кт деньги (черновики и проведённые)
    codes = dict(db.execute(select(Account.id, Account.code)).all())
    supplier_accounts = [i for i, c in codes.items() if _under(c, (SUPPLIER_ROOT,))]
    money_accounts = [i for i, c in codes.items() if _under(c, MONEY_ROOTS)]
    q = (select(Posting.dt_counterparty_id, func.count(), func.coalesce(func.sum(Posting.amount_rub), 0),
                func.max(Operation.op_date))
         .join(Operation, Operation.id == Posting.operation_id)
         .where(Operation.organization_id == organization_id, Operation.status.in_(("draft", "posted")),
                Posting.debit_account_id.in_(supplier_accounts), Posting.credit_account_id.in_(money_accounts),
                Posting.dt_counterparty_id.is_not(None))
         .group_by(Posting.dt_counterparty_id))
    if legal_entity_id:
        q = q.where(Operation.legal_entity_id == legal_entity_id)
    for cp_id, count, amount, last in db.execute(q):
        s = get(cp_id)
        s.payments, s.paid, s.last_payment = count, amount, last

    # реестр накладных «ПОСТАВЩИКИ» — накладные, не созданные загрузкой приходных накладных
    own = select(PurchaseReceipt.supplier_invoice_id).where(PurchaseReceipt.supplier_invoice_id.is_not(None),
                                                            PurchaseReceipt.counterparty_id == SupplierInvoice.counterparty_id)
    q = (select(SupplierInvoice.counterparty_id, func.count(), func.coalesce(func.sum(SupplierInvoice.amount), 0))
         .where(SupplierInvoice.organization_id == organization_id, SupplierInvoice.id.not_in(own))
         .group_by(SupplierInvoice.counterparty_id))
    if legal_entity_id:
        q = q.where(SupplierInvoice.legal_entity_id == legal_entity_id)
    for cp_id, count, amount in db.execute(q):
        s = get(cp_id)
        s.invoices, s.invoices_amount = count, amount

    for cp in db.scalars(select(Counterparty).where(Counterparty.id.in_(by_id))):
        by_id[cp.id].name, by_id[cp.id].inn = cp.name, cp.inn or ""
    receipts = sorted((s for s in by_id.values() if s.receipts), key=lambda s: s.name.lower())
    payments = sorted((s for s in by_id.values() if s.payments or s.invoices), key=lambda s: s.name.lower())
    unmatched = [s for s in receipts if not s.payments and not s.invoices]
    candidates = [s for s in payments if not s.receipts]
    for s in unmatched:
        s.suggestions = suggest(s, candidates)
    return MatchLists(receipts, payments, unmatched)


def similarity(a: str, b: str) -> float:
    """Похожесть названий без организационно-правовой формы и кавычек: одно содержит другое целиком — 0,95."""
    na, nb = _norm(a), _norm(b)
    if not na or not nb:
        return 0.0
    if na == nb:
        return 1.0
    short, long_ = sorted((na, nb), key=len)
    if len(short) >= 4 and short in long_:
        return 0.95
    matcher = SequenceMatcher(None, na, nb)
    if matcher.real_quick_ratio() < SUGGEST_MIN or matcher.quick_ratio() < SUGGEST_MIN:
        return 0.0  # заведомо не похожи — без долгого сравнения
    return matcher.ratio()


def suggest(s: Supplier, candidates: list[Supplier], limit: int = 3) -> list[tuple[Supplier, float]]:
    found = [(c, score) for c in candidates if (score := similarity(s.name, c.name)) >= SUGGEST_MIN]
    found.sort(key=lambda x: (-x[1], x[0].name.lower()))
    return found[:limit]


def _sheet(ws, headers: list[tuple[str, int]], rows: list[list], money_cols: set[int]) -> None:
    ws.append([h for h, _ in headers])
    for i, (_, width) in enumerate(headers, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font = Font(bold=True)
        cell.fill = PatternFill("solid", fgColor="E8EEF8")
        cell.alignment = Alignment(wrap_text=True, vertical="center")
        ws.column_dimensions[get_column_letter(i)].width = width
    for row in rows:
        ws.append(row)
        for col in money_cols:
            ws.cell(row=ws.max_row, column=col).number_format = MONEY_FORMAT
    ws.freeze_panes = "A2"
    ws.auto_filter.ref = ws.dimensions


def workbook(lists: MatchLists) -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "Сопоставление"
    pay_title = "Из оплат и реестра"
    _sheet(ws, [("ID (накладные)", 10), ("Поставщик из накладных", 40), ("ИНН", 14), ("Накладных", 10),
                ("Сумма накладных", 16), ("Подсказка: похожий из оплат", 40), ("Похожесть, %", 11),
                ("Сопоставить с (из оплат)", 40), ("Комментарий", 30)],
           [[s.id, s.name, s.inn, s.receipts, s.receipts_amount,
             s.suggestions[0][0].name if s.suggestions else None,
             round(s.suggestions[0][1] * 100) if s.suggestions else None, None, None] for s in lists.unmatched],
           {5})
    highlight = PatternFill("solid", fgColor="FFF4CC")
    for r in range(2, ws.max_row + 1):
        ws.cell(row=r, column=8).fill = highlight
    if lists.payments:
        dv = DataValidation(type="list", formula1=f"'{pay_title}'!$B$2:$B${len(lists.payments) + 1}",
                            allow_blank=True, showErrorMessage=False)
        dv.add(f"H2:H{max(ws.max_row, 2) + 500}")
        ws.add_data_validation(dv)

    ws = wb.create_sheet("Из накладных")
    _sheet(ws, [("ID", 10), ("Поставщик", 40), ("ИНН", 14), ("Накладных", 10), ("Сумма накладных", 16),
                ("Первая", 12), ("Последняя", 12), ("Оплат", 8), ("Оплачено", 16), ("В реестре", 10),
                ("Есть оплаты или реестр", 12)],
           [[s.id, s.name, s.inn, s.receipts, s.receipts_amount, s.first_receipt, s.last_receipt, s.payments, s.paid,
             s.invoices, "да" if s.payments or s.invoices else "нет"] for s in lists.receipts],
           {5, 9})
    ws = wb.create_sheet(pay_title)
    _sheet(ws, [("ID", 10), ("Поставщик", 40), ("ИНН", 14), ("Оплат", 8), ("Оплачено", 16), ("Последняя оплата", 14),
                ("Накладных в реестре", 12), ("Сумма в реестре", 16), ("Есть в накладных", 12)],
           [[s.id, s.name, s.inn, s.payments, s.paid, s.last_payment, s.invoices, s.invoices_amount,
             "да" if s.receipts else "нет"] for s in lists.payments],
           {5, 8})
    for sheet in wb.worksheets:
        for row in sheet.iter_rows(min_row=2):
            for cell in row:
                if isinstance(cell.value, dt.date):
                    cell.number_format = "DD.MM.YYYY"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
