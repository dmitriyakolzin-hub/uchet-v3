"""Приходные накладные поставщиков (docs/TZ.md, раздел 37, «Детали 29.1»).

Файл — выгрузка «Образ: Приходная накладная» учётной программы: строка = товар накладной. Накладная — наш номер +
дата + поставщик. Чего нет в справочниках, создаётся: поставщики (по наименованию), товары (по коду), склады.
По накладной:
- строки в реестре закупок (цена за единицу = сумма ÷ количество: в файле цена бывает за тару);
- операция журнала Дт 10/41 [товар, склад] — Кт 60.01 [поставщик, договор] (черновик или проведённая);
- накладная в реестре «Накладные поставщиков» платёжного календаря: уже загруженная там с той же суммой и датой
  привязывается, иначе создаётся новая.
Повторная загрузка не задваивает: неизменённые накладные пропускаются, изменённые — заменяются.
"""

import datetime as dt
import hashlib
import io
import re
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from openpyxl import load_workbook
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.money import round_money
from app.models import (
    Account,
    Counterparty,
    LegalEntity,
    Nomenclature,
    Operation,
    PurchaseReceipt,
    PurchaseReceiptLine,
    SupplierInvoice,
    Unit,
    User,
    Warehouse,
)
from app.schemas.journal import AnalyticsIn, OperationIn, PostingIn
from app.services import journal, suppliers
from app.services.excel_import import ExcelError, RowProblem, _text
from app.services.journal import JournalError
from app.services.period import PeriodClosedError

ZERO = Decimal("0.00")
MAX_ROWS = 60000
MAX_LINES = 100  # строк в одной операции журнала
CREDIT_ACCOUNT = "60.01"
HEADERS = {
    "дата": "date", "дата документа": "date", "номер": "number", "№": "number", "номер документа": "number",
    "вход. номер": "in_number", "входящий номер": "in_number", "вход. дата": "in_date", "входящая дата": "in_date",
    "поставщик (наименование)": "supplier", "поставщик": "supplier", "контрагент": "supplier",
    "склад (наименование)": "warehouse", "склад": "warehouse", "счет-фактура": "tax_invoice",
    "номенклатура (код)": "item_code", "код номенклатуры": "item_code", "номенклатура (наименование)": "item",
    "номенклатура": "item", "количество": "quantity", "цена с ндс": "price", "цена": "price",
    "сумма с ндс": "amount", "сумма": "amount", "сумма ндс": "vat", "ставка ндс": "vat_rate",
    "единица измерения (название)": "unit", "единица измерения": "unit", "ед. изм.": "unit",
    "номенклатура поставщика (название)": "supplier_item", "тара (название)": "tare",
    "количество в таре": "tare_quantity",
}
REQUIRED = {"date": "Дата", "number": "Номер", "supplier": "Поставщик (наименование)",
            "warehouse": "Склад (наименование)", "item": "Номенклатура (наименование)", "quantity": "Количество",
            "amount": "Сумма с НДС", "unit": "Единица измерения (название)"}
# единицы, которых может не быть в общем справочнике: ОКЕИ → (краткое, полное)
KNOWN_UNITS = {"кг": ("166", "Килограмм"), "шт": ("796", "Штука"), "л": ("112", "Литр"), "г": ("163", "Грамм"),
               "т": ("168", "Тонна"), "м": ("006", "Метр"), "пар": ("715", "Пара"), "упак": ("778", "Упаковка")}


class PurchaseError(ValueError):
    pass


@dataclass
class Row:
    number: int  # строка файла
    doc_number: str
    doc_date: dt.date
    in_number: str | None
    in_date: dt.date | None
    tax_invoice: str | None
    supplier: str
    warehouse: str
    item_code: str
    item: str
    unit: str
    quantity: Decimal
    amount: Decimal
    vat: Decimal
    vat_rate: Decimal | None
    file_price: Decimal | None
    supplier_item: str | None
    tare: str | None
    tare_quantity: Decimal | None


@dataclass
class Doc:
    key: tuple[str, dt.date, str]  # номер, дата, поставщик (как в файле)
    rows: list[Row] = field(default_factory=list)
    error: str | None = None

    @property
    def first(self) -> Row:
        return self.rows[0]

    @property
    def title(self) -> str:
        return f"Накладная № {self.key[0]} от {self.key[1]:%d.%m.%Y} ({self.key[2]})"


@dataclass
class ImportResult:
    rows: int = 0
    documents: int = 0
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    lines: int = 0
    zero_lines: int = 0  # строки с нулевой суммой: идут в количество, но не в цены и не в журнал
    amount: Decimal = ZERO
    new_counterparties: list[str] = field(default_factory=list)
    new_items: list[str] = field(default_factory=list)  # «код наименование»
    new_warehouses: list[str] = field(default_factory=list)
    new_units: list[str] = field(default_factory=list)
    invoices_created: int = 0
    invoices_linked: int = 0
    operations: int = 0
    posted: int = 0
    not_posted: list[tuple[str, str]] = field(default_factory=list)  # накладная, что мешает провести
    errors: list[tuple[int, str]] = field(default_factory=list)


# --- Разбор файла ---


def _title(value) -> str:
    return _text(value).lower().replace("ё", "е").rstrip("*").strip()


def _day(value, title: str, required: bool = True) -> dt.date | None:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = _text(value)
    if not text:
        if required:
            raise RowProblem(f"Не указано «{title}»")
        return None
    match = re.match(r"^(\d{1,2})\.(\d{1,2})\.(\d{4}|\d{2})\b", text) or re.match(r"^(\d{4})-(\d{2})-(\d{2})\b", text)
    if match:
        a, b, c = match.groups()
        try:
            if len(a) == 4:
                return dt.date(int(a), int(b), int(c))
            return dt.date(int(c) + (2000 if len(c) == 2 else 0), int(b), int(a))
        except ValueError:
            pass
    raise RowProblem(f"«{title}»: «{text}» — укажите дату в виде ДД.ММ.ГГГГ")


def _number(value, title: str, places: int, required: bool = False) -> Decimal | None:
    """Число ≥ 0 с округлением до places знаков (суммы в выгрузке бывают с «хвостом»)."""
    if value is None or _text(value) == "":
        if required:
            raise RowProblem(f"Не указано «{title}»")
        return None
    if isinstance(value, bool):
        raise RowProblem(f"«{title}»: нужно число")
    if isinstance(value, (int, float)):
        number = Decimal(str(value))
    else:
        text = _text(value).replace(" ", "").replace(" ", "").replace(",", ".")
        try:
            number = Decimal(text)
        except InvalidOperation:
            raise RowProblem(f"«{title}»: «{_text(value)}» — не число") from None
    if not number.is_finite():
        raise RowProblem(f"«{title}»: нужно число")
    if number < 0:
        raise RowProblem(f"«{title}»: отрицательное число — загружаются только приходы")
    rounded = number.quantize(Decimal(1).scaleb(-places), rounding=ROUND_HALF_UP)
    if len(rounded.as_tuple().digits) > 18:
        raise RowProblem(f"«{title}»: слишком большое число")
    return rounded


def _short(value, limit: int) -> str | None:
    text = _text(value)
    return text[:limit] if text else None


def read(raw: bytes) -> tuple[list[Doc], int]:
    """Документы файла и число строк с данными. Строка заголовков — среди первых 30 строк; строки без даты
    и номера (итоги) пропускаются."""
    if not raw.startswith(b"PK"):
        raise ExcelError("Это не файл Excel (.xlsx). Сохраните файл в формате «Книга Excel (.xlsx)»")
    try:
        wb = load_workbook(io.BytesIO(raw), read_only=True, data_only=True)
    except (zipfile.BadZipFile, KeyError, ValueError, OSError) as exc:
        raise ExcelError(f"Не удалось прочитать файл Excel: {exc}") from None
    try:
        ws = wb.worksheets[0]
        positions: dict[str, int] = {}
        docs: dict[tuple, Doc] = {}
        bad: list[tuple[int, str]] = []
        count = 0
        for number, values in enumerate(ws.iter_rows(values_only=True), start=1):
            if not positions:
                if number > 30:
                    break
                found: dict[str, int] = {}
                for i, value in enumerate(values):
                    key = HEADERS.get(_title(value))
                    if key and key not in found:
                        found[key] = i
                if {"date", "number", "item"} <= found.keys():
                    missing = [t for k, t in REQUIRED.items() if k not in found]
                    if missing:
                        raise ExcelError("В строке заголовков нет колонок: " + ", ".join(f"«{m}»" for m in missing))
                    positions = found
                continue
            cell = {key: values[i] if i < len(values) else None for key, i in positions.items()}
            if _text(cell["number"]) == "" and _text(cell["supplier"]) == "":
                continue  # итоги, пустые строки
            count += 1
            if count > MAX_ROWS:
                raise ExcelError(f"В файле больше {MAX_ROWS} строк — разделите его на части (например, по месяцам)")
            doc_number, supplier = _text(cell["number"])[:50], _text(cell["supplier"])
            try:
                doc_date = _day(cell["date"], "Дата")
            except RowProblem as exc:
                bad.append((number, str(exc)))
                continue
            doc = docs.setdefault((doc_number, doc_date, supplier.lower()), Doc((doc_number, doc_date, supplier)))
            try:
                if not doc_number:
                    raise RowProblem("Не указан номер накладной")
                if not supplier:
                    raise RowProblem("Не указан поставщик")
                for key in ("warehouse", "item", "unit"):
                    if not _text(cell[key]):
                        raise RowProblem(f"Не указано «{REQUIRED[key]}»")
                quantity = _number(cell["quantity"], "Количество", 3, required=True)
                amount = _number(cell["amount"], "Сумма с НДС", 2, required=True)
                vat = _number(cell.get("vat"), "Сумма НДС", 2) or ZERO
                if quantity == 0 and amount > 0:
                    raise RowProblem("Сумма без количества")
                if vat > amount:
                    raise RowProblem("НДС больше суммы")
                row = Row(
                    number=number, doc_number=doc_number, doc_date=doc_date,
                    in_number=_short(cell.get("in_number"), 50), in_date=_day(cell.get("in_date"), "Вход. дата", False),
                    tax_invoice=_short(cell.get("tax_invoice"), 50), supplier=supplier[:255],
                    warehouse=_text(cell["warehouse"])[:255], item_code=_text(cell.get("item_code"))[:100],
                    item=_text(cell["item"])[:255], unit=_text(cell["unit"]).lower().rstrip("."),
                    quantity=quantity, amount=amount, vat=vat, vat_rate=_number(cell.get("vat_rate"), "Ставка НДС", 2),
                    file_price=_number(cell.get("price"), "Цена с НДС", 2),
                    supplier_item=_short(cell.get("supplier_item"), 255), tare=_short(cell.get("tare"), 100),
                    tare_quantity=_number(cell.get("tare_quantity"), "Количество в таре", 3),
                )
            except RowProblem as exc:
                doc.error = doc.error or f"строка {number}: {exc}"
                doc.rows.append(None)  # type: ignore[arg-type]
                continue
            doc.rows.append(row)
        if not positions:
            raise ExcelError("Не найдена строка заголовков: нужны колонки «Дата», «Номер», «Поставщик (наименование)», "
                             "«Склад (наименование)», «Номенклатура (наименование)», «Количество», «Сумма с НДС», "
                             "«Единица измерения (название)»")
    finally:
        wb.close()
    result = list(docs.values())
    for number, message in bad:
        orphan = Doc(("", dt.date.min, ""))
        orphan.error = f"строка {number}: {message}"
        result.append(orphan)
    return result, count


def _hash(doc: Doc) -> str:
    first = doc.first
    parts = [first.in_number, first.in_date, first.tax_invoice]
    for r in doc.rows:
        parts += [r.item_code or r.item.lower(), r.warehouse.lower(), r.unit, r.quantity, r.amount, r.vat, r.vat_rate,
                  r.file_price, r.supplier_item, r.tare, r.tare_quantity]
    return hashlib.sha256("|".join("" if p is None else str(p) for p in parts).encode()).hexdigest()


# --- Справочники ---


class _Refs:
    """Поставщики, товары, склады, единицы: находит, а чего нет — создаёт (до разноски накладных)."""

    def __init__(self, db: Session, organization_id: int, account: Account, result: ImportResult):
        self.db, self.org, self.result = db, organization_id, result
        self.kind = "goods" if account.code.startswith("41") else "material"
        self.lookup = suppliers._Lookup(db, organization_id)
        self.cps: dict[str, Counterparty] = {}
        items = list(db.scalars(select(Nomenclature).where(Nomenclature.organization_id == organization_id)))
        self.by_code = {n.article: n for n in items if n.article}
        self.by_name: dict[str, list[Nomenclature]] = defaultdict(list)
        for n in items:
            self.by_name[n.name.lower()].append(n)
        self.warehouses = {w.name.lower(): w for w in db.scalars(
            select(Warehouse).where(Warehouse.organization_id == organization_id).order_by(Warehouse.is_active.desc(), Warehouse.id.desc()))}
        self.units = {u.short_name.lower().rstrip("."): u for u in db.scalars(select(Unit))}

    def counterparty(self, name: str) -> Counterparty:
        key = name.lower()
        if key not in self.cps:
            cp = self.lookup.counterparty(name, None)
            if cp is None:
                cp = Counterparty(organization_id=self.org, name=name, kind="person", is_supplier=True)
                self.db.add(cp)
                self.result.new_counterparties.append(name)
            elif not cp.is_supplier:
                cp.is_supplier = True
            self.cps[key] = cp
        return self.cps[key]

    def unit(self, short: str) -> Unit:
        if short not in self.units:
            known = KNOWN_UNITS.get(short)
            if known is None:
                raise RowProblem(f"единица «{short}» не найдена в справочнике «Единицы измерения» — добавьте её")
            unit = self.db.scalar(select(Unit).where(Unit.okei == known[0]))
            if unit is None:
                unit = Unit(okei=known[0], short_name=short, name=known[1])
                self.db.add(unit)
                self.result.new_units.append(short)
            self.units[short] = unit
        return self.units[short]

    def item(self, row: Row) -> Nomenclature:
        if row.item_code and row.item_code in self.by_code:
            return self.by_code[row.item_code]
        same = [n for n in self.by_name.get(row.item.lower(), []) if not n.article or not row.item_code]
        if len(same) == 1:
            found = same[0]
            if row.item_code and not found.article:
                found.article = row.item_code
                self.by_code[row.item_code] = found
            return found
        unit = self.unit(row.unit)
        self.db.flush()
        item = Nomenclature(organization_id=self.org, name=row.item, article=row.item_code, unit_id=unit.id,
                            kind=self.kind)
        self.db.add(item)
        self.result.new_items.append(f"{row.item_code} {row.item}".strip())
        if row.item_code:
            self.by_code[row.item_code] = item
        self.by_name[row.item.lower()].append(item)
        return item

    def warehouse(self, name: str) -> Warehouse:
        key = name.lower()
        if key not in self.warehouses:
            wh = Warehouse(organization_id=self.org, name=name)
            self.db.add(wh)
            self.warehouses[key] = wh
            self.result.new_warehouses.append(name)
        return self.warehouses[key]


def stock_accounts(db: Session) -> list[Account]:
    """Счета, на которые приходуются накладные: количественные, без субсчетов, с аналитикой «Номенклатура»."""
    parents = set(db.scalars(select(Account.parent_id).where(Account.parent_id.is_not(None))))
    return [a for a in db.scalars(select(Account).where(Account.is_quantitative.is_(True), Account.is_active.is_(True))
                                  .order_by(Account.code))
            if a.id not in parents and "nomenclature" in {x.kind for x in a.analytics}]


# --- Загрузка ---


def _postings(doc_lines: list[PurchaseReceiptLine], debit: Account, credit: Account, counterparty_id: int,
              contract_id: int | None, warehouses: dict[int, Warehouse]) -> list[PostingIn]:
    debit_kinds = {a.kind for a in debit.analytics}
    credit_kinds = {a.kind for a in credit.analytics}
    result = []
    for line in doc_lines:
        if line.amount <= 0:
            continue
        dt_values = {"nomenclature": line.nomenclature_id, "warehouse": line.warehouse_id,
                     "cfo": warehouses[line.warehouse_id].cfo_id}
        ct_values = {"counterparty": counterparty_id, "contract": contract_id}
        result.append(PostingIn(
            debit_account_id=debit.id, credit_account_id=credit.id, amount=line.amount,
            quantity=line.quantity if debit.is_quantitative else None,
            debit=AnalyticsIn(**{k: v for k, v in dt_values.items() if k in debit_kinds}),
            credit=AnalyticsIn(**{k: v for k, v in ct_values.items() if k in credit_kinds})))
    return result


def _description(receipt: PurchaseReceipt, supplier: str) -> str:
    text = f"Приходная накладная № {receipt.number} от {receipt.doc_date:%d.%m.%Y}"
    if receipt.in_number:
        text += f" (вх. № {receipt.in_number}" + (f" от {receipt.in_date:%d.%m.%Y}" if receipt.in_date else "") + ")"
    return f"{text}, {supplier}"


class _Numbers:
    """Номера операций журнала: строка организации блокируется один раз, дальше номера идут подряд."""

    def __init__(self, db: Session, organization_id: int):
        self.db, self.org, self.last = db, organization_id, None

    def next(self) -> int:
        if self.last is None:
            self.last = journal.next_number(self.db, self.org) - 1
        self.last += 1
        return self.last


def _operation(db: Session, receipt: PurchaseReceipt, postings: list[PostingIn], supplier: str, user: User,
               post: bool, result: ImportResult, title: str, numbers: _Numbers) -> None:
    op = db.get(Operation, receipt.operation_id) if receipt.operation_id else None
    if op is not None and op.status == "cancelled":
        op = None  # аннулированную не трогаем — создаём новую
    if not postings:
        if op is not None and op.status == "draft":
            db.delete(op)
        elif op is not None:
            journal.cancel(db, op, user)
        receipt.operation_id = None
        return
    if len(postings) > MAX_LINES:
        raise RowProblem(f"в накладной больше {MAX_LINES} строк с суммой — операция журнала не создаётся")
    was_posted = op is not None and op.status == "posted"
    body = OperationIn(legal_entity_id=receipt.legal_entity_id, op_date=receipt.doc_date,
                       description=_description(receipt, supplier), postings=postings)
    if op is None:
        op = Operation(organization_id=receipt.organization_id, created_by=user.id, status="draft")
        journal.save_draft(db, op, body, user)
        op.number = numbers.next()
        db.add(op)
        db.flush()
        journal._event(db, op, user, "created")
        result.operations += 1
    else:
        if was_posted:
            journal.unpost(db, op, user)
        journal.save_draft(db, op, body, user)
        db.flush()
    receipt.operation_id = op.id
    if post or was_posted:
        try:
            journal.post(db, op, user)
        except JournalError as exc:
            if isinstance(exc, PeriodClosedError):
                raise
            result.not_posted.append((title, str(exc)[:500]))
        else:
            result.posted += 1


def owns_invoice(receipt: PurchaseReceipt, inv: SupplierInvoice) -> bool:
    """Накладную в календаре создала загрузка (а не привязала загруженную раньше из реестра «ПОСТАВЩИКИ»)."""
    return inv.number == receipt.number and inv.doc_date == receipt.doc_date


class _Invoices:
    """Накладные юрлица в реестре платёжного календаря (загружаются один раз) и уже привязанные к приходным."""

    def __init__(self, db: Session, organization_id: int, legal_entity_id: int):
        self.by_cp: dict[int, list[SupplierInvoice]] = defaultdict(list)
        for inv in db.scalars(select(SupplierInvoice).where(
                SupplierInvoice.organization_id == organization_id, SupplierInvoice.legal_entity_id == legal_entity_id,
                SupplierInvoice.kind == "invoice").order_by(SupplierInvoice.id)):
            self.by_cp[inv.counterparty_id].append(inv)
        self.taken = set(db.scalars(select(PurchaseReceipt.supplier_invoice_id).where(
            PurchaseReceipt.organization_id == organization_id, PurchaseReceipt.supplier_invoice_id.is_not(None))))


def _invoice(db: Session, receipt: PurchaseReceipt, contract_id: int | None, user: User, result: ImportResult,
             known: _Invoices) -> None:
    """Накладная в реестре платёжного календаря: привязать уже загруженную (та же сумма и дата) или создать."""
    inv = db.get(SupplierInvoice, receipt.supplier_invoice_id) if receipt.supplier_invoice_id else None
    if receipt.amount <= 0:
        if inv is not None:
            state = suppliers.states(db, [inv])[0]
            if state.paid + state.planned > 0:
                raise RowProblem("сумма стала нулевой, а по накладной в календаре уже есть оплаты или заявки")
            if owns_invoice(receipt, inv):
                db.delete(inv)
            receipt.supplier_invoice_id = None
        return
    if inv is not None:
        if inv.amount != receipt.amount:
            state = suppliers.states(db, [inv])[0]
            if state.paid + state.planned > receipt.amount:
                raise RowProblem(f"новая сумма {receipt.amount} меньше оплаченного и запланированного в календаре")
            inv.amount = receipt.amount
        return
    taken = known.taken
    dates = {receipt.doc_date} | ({receipt.in_date} if receipt.in_date else set())
    same_cp = known.by_cp[receipt.counterparty_id]
    for cand in same_cp:
        if cand.doc_date in dates and cand.amount == receipt.amount and cand.id not in taken:
            receipt.supplier_invoice_id = cand.id
            taken.add(cand.id)
            result.invoices_linked += 1
            return
    same_number = next((i for i in same_cp if i.number == receipt.number and i.doc_date == receipt.doc_date), None)
    if same_number is not None and same_number.id not in taken:
        state = suppliers.states(db, [same_number])[0]
        if state.paid + state.planned > receipt.amount:
            raise RowProblem("в календаре уже есть накладная с этим номером, оплаченная на большую сумму")
        same_number.amount = receipt.amount
        receipt.supplier_invoice_id = same_number.id
        taken.add(same_number.id)
        result.invoices_linked += 1
        return
    inv = SupplierInvoice(organization_id=receipt.organization_id, legal_entity_id=receipt.legal_entity_id,
                          counterparty_id=receipt.counterparty_id, contract_id=contract_id, kind="invoice",
                          number=receipt.number, doc_date=receipt.doc_date, amount=receipt.amount, created_by=user.id)
    db.add(inv)
    db.flush()
    receipt.supplier_invoice_id = inv.id
    taken.add(inv.id)
    same_cp.append(inv)
    result.invoices_created += 1


@dataclass
class MonthInfo:
    month: str  # ГГГГ-ММ
    documents: int
    rows: int
    amount: Decimal


def scan(raw: bytes) -> tuple[list[MonthInfo], int, list[tuple[int, str]]]:
    """Месяцы файла (загрузка идёт по месяцам, чтобы запрос укладывался в ограничение времени), число строк
    и строки, которые не отнести ни к одной накладной."""
    docs, count = read(raw)
    months: dict[str, MonthInfo] = {}
    errors = []
    for doc in docs:
        if not doc.key[0]:
            errors.append((0, doc.error or ""))
            continue
        key = f"{doc.key[1]:%Y-%m}"
        info = months.setdefault(key, MonthInfo(key, 0, 0, ZERO))
        info.documents += 1
        info.rows += len(doc.rows)
        info.amount += sum((r.amount for r in doc.rows if r is not None), ZERO)
    return sorted(months.values(), key=lambda m: m.month), count, errors


def import_receipts(db: Session, organization_id: int, user: User, raw: bytes, legal_entity_id: int,
                    account_id: int | None = None, post: bool = False, dry_run: bool = False,
                    month: str | None = None) -> ImportResult:
    entity = db.get(LegalEntity, legal_entity_id)
    if entity is None or entity.organization_id != organization_id:
        raise PurchaseError("Юрлицо не найдено в этой организации")
    accounts = stock_accounts(db)
    if account_id is None:
        account = next((a for a in accounts if a.code == "10"), accounts[0] if accounts else None)
    else:
        account = next((a for a in accounts if a.id == account_id), None)
    if account is None:
        raise PurchaseError("Счёт для прихода — количественный счёт без субсчетов с аналитикой «Номенклатура» (10, 41…)")
    credit = db.scalar(select(Account).where(Account.code == CREDIT_ACCOUNT))
    if credit is None:
        raise PurchaseError(f"В плане счетов нет счёта {CREDIT_ACCOUNT}")
    docs, count = read(raw)
    if month is not None:
        docs = [d for d in docs if d.key[0] and f"{d.key[1]:%Y-%m}" == month]
        count = sum(len(d.rows) for d in docs)
    result = ImportResult(rows=count)
    outer = db.begin_nested()
    try:
        _run(db, organization_id, user, entity, account, credit, docs, post, result)
    except BaseException:
        outer.rollback()
        raise
    if dry_run:
        outer.rollback()
    else:
        outer.commit()
    return result


def _run(db, organization_id, user, entity, account, credit, docs, post, result) -> None:
    refs = _Refs(db, organization_id, account, result)
    resolved: list[tuple[Doc, Counterparty, list]] = []
    for doc in docs:
        if doc.error:
            result.errors.append((next((r.number for r in doc.rows if r), 0), f"{doc.title}: {doc.error}"
                                  if doc.key[0] else doc.error))
            continue
        try:
            cp = refs.counterparty(doc.key[2])
            lines = [(r, refs.item(r), refs.warehouse(r.warehouse)) for r in doc.rows]
        except RowProblem as exc:
            result.errors.append((doc.first.number, f"{doc.title}: {exc}"))
            continue
        resolved.append((doc, cp, lines))
    db.flush()
    existing = {(r.counterparty_id, r.number, r.doc_date): r for r in db.scalars(select(PurchaseReceipt).where(
        PurchaseReceipt.legal_entity_id == entity.id))}
    warehouses = {w.id: w for w in refs.warehouses.values()}
    known = _Invoices(db, organization_id, entity.id)
    numbers = _Numbers(db, organization_id)
    for doc, cp, lines in resolved:
        result.documents += 1
        number, doc_date, _ = doc.key
        digest = _hash(doc)
        receipt = existing.get((cp.id, number, doc_date))
        if receipt is not None and receipt.content_hash == digest:
            result.unchanged += 1
            continue
        savepoint = db.begin_nested()
        snapshot = (result.operations, result.posted, len(result.not_posted), result.invoices_created,
                    result.invoices_linked)
        try:
            first = doc.first
            is_new = receipt is None
            if is_new:
                receipt = PurchaseReceipt(organization_id=organization_id, legal_entity_id=entity.id,
                                          counterparty_id=cp.id, number=number, doc_date=doc_date, created_by=user.id)
                db.add(receipt)
            else:
                receipt.updated_at = dt.datetime.now(dt.timezone.utc)
                receipt.lines.clear()
            receipt.in_number, receipt.in_date, receipt.tax_invoice = first.in_number, first.in_date, first.tax_invoice
            receipt.content_hash = digest
            new_lines = []
            for line_no, (row, item, wh) in enumerate(lines, start=1):
                price = (row.amount / row.quantity).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP) \
                    if row.amount > 0 and row.quantity > 0 else None
                new_lines.append(PurchaseReceiptLine(
                    line_no=line_no, nomenclature_id=item.id, warehouse_id=wh.id, quantity=row.quantity,
                    amount=row.amount, vat=row.vat, vat_rate=row.vat_rate, price=price, file_price=row.file_price,
                    supplier_item=row.supplier_item, tare=row.tare, tare_quantity=row.tare_quantity))
            receipt.lines.extend(new_lines)
            receipt.amount = round_money(sum((r.amount for r, _, _ in lines), ZERO))
            receipt.vat = round_money(sum((r.vat for r, _, _ in lines), ZERO))
            db.flush()
            contract_id = refs.lookup.contract(entity.id, cp.id)
            _operation(db, receipt, _postings(new_lines, account, credit, cp.id, contract_id, warehouses),
                       cp.name, user, post, result, doc.title, numbers)
            _invoice(db, receipt, contract_id, user, result, known)
            db.flush()
        except (RowProblem, JournalError, suppliers.SupplierError) as exc:
            savepoint.rollback()
            (result.operations, result.posted, kept, result.invoices_created, result.invoices_linked) = snapshot
            del result.not_posted[kept:]
            known = _Invoices(db, organization_id, entity.id)  # созданные в откатанной точке — не в базе
            if not is_new:
                db.refresh(receipt)
            result.errors.append((doc.first.number, f"{doc.title}: {exc}"))
            continue
        savepoint.commit()
        existing[(cp.id, number, doc_date)] = receipt
        result.created += is_new
        result.updated += not is_new
        result.lines += len(lines)
        result.zero_lines += sum(1 for r, _, _ in lines if r.amount == 0)
        result.amount += receipt.amount
    result.errors.sort()
