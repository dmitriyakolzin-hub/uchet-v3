"""Даты оплаты из платёжного календаря владельца (docs/TZ.md, раздел 37, «Детали 29.7»).

Лист «ПОСТАВЩИКИ» (тип документа, дата, №, сумма, контрагент, «Дата оплаты») сопоставляется с накладными
поставщиков выбранного юрлица: по типу, номеру и дате документа; несколько — по контрагенту (с другими названиями).
Строки с прошедшей датой оплаты отмечают накладную оплаченной этой датой (как «Оплачено до даты…», 29.4)."""

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Counterparty, LegalEntity, SupplierInvoice
from app.services import suppliers
from app.services.excel_import import RowProblem, _text

STATUS_TITLES = {
    "ok": "Найдено",
    "amount": "Найдено, сумма другая",
    "similar": "Похоже: номер совпал, дата другая",
    "paid": "Уже оплачено",
    "ambiguous": "Несколько накладных",
    "repeat": "Повтор строки",
    "not_found": "Не найдено",
    "no_date": "Без даты оплаты",
    "future": "Дата оплаты в будущем",
    "skipped": "Не загружается",
}
CHECKED = {"ok", "amount"}  # отмечены по умолчанию
SELECTABLE = CHECKED | {"similar"}  # можно отметить


@dataclass
class Line:
    row: int
    kind: str | None
    number: str
    doc_date: dt.date | None
    counterparty: str
    amount: Decimal | None
    paid_on: dt.date | None
    status: str
    note: str = ""
    invoice_id: int | None = None
    invoice_number: str = ""
    invoice_date: dt.date | None = None
    invoice_counterparty: str = ""
    invoice_amount: Decimal | None = None
    remaining: Decimal | None = None  # ещё не оплачено и не запланировано заявками


def _amount(value) -> Decimal | None:
    try:
        return suppliers._decimal(value, "Сумма", 2)
    except RowProblem:
        return None


def preview(db: Session, organization_id: int, legal_entity_id: int, raw: bytes, today: dt.date) -> list[Line]:
    entity = db.get(LegalEntity, legal_entity_id)
    if entity is None or entity.organization_id != organization_id:
        raise suppliers.SupplierError("Юрлицо не найдено в этой организации")
    rows = suppliers._read(raw)
    invoices = list(db.scalars(select(SupplierInvoice).where(SupplierInvoice.organization_id == organization_id,
                                                             SupplierInvoice.legal_entity_id == legal_entity_id)))
    state = {s.invoice.id: s for s in suppliers.states(db, invoices)} if invoices else {}
    names = dict(db.execute(select(Counterparty.id, Counterparty.name).where(
        Counterparty.id.in_({i.counterparty_id for i in invoices}))).all()) if invoices else {}
    exact: dict[tuple, list[SupplierInvoice]] = defaultdict(list)
    by_number: dict[tuple, list[SupplierInvoice]] = defaultdict(list)
    for inv in invoices:
        exact[inv.kind, inv.number, inv.doc_date].append(inv)
        by_number[inv.kind, inv.number].append(inv)
    lookup = suppliers._Lookup(db, organization_id)
    used: set[int] = set()
    result = []
    for number, row in rows:
        name = _text(row.get("counterparty"))
        line = Line(row=number, kind=None, number=_text(row.get("number")), doc_date=None, counterparty=name,
                    amount=_amount(row.get("amount")), paid_on=None, status="skipped")
        result.append(line)
        try:
            line.kind = suppliers._kind(row.get("kind"))
            line.doc_date = suppliers._doc_date(row.get("date"))
            if not line.number:
                raise RowProblem("Не указан № документа")
            if _text(row.get("paid_on")):
                try:
                    line.paid_on = suppliers._doc_date(row.get("paid_on"))
                except RowProblem:
                    raise RowProblem(f"«Дата оплаты»: «{_text(row.get('paid_on'))}» — не дата") from None
        except RowProblem as exc:
            line.note = str(exc)
            continue
        try:
            cp = lookup.counterparty(name, None) if name else None
        except RowProblem:
            cp = None
        found = exact.get((line.kind, line.number, line.doc_date), [])
        if len(found) > 1 and cp is not None:
            found = [i for i in found if i.counterparty_id == cp.id] or found
        status = "ok"
        if not found:
            similar = [i for i in by_number.get((line.kind, line.number), [])
                       if cp is None or i.counterparty_id == cp.id]
            found, status = (similar, "similar") if len(similar) == 1 else ([], "not_found")
        if len(found) > 1:
            line.status, line.note = "ambiguous", f"Накладных с этим номером и датой: {len(found)}"
            continue
        if found:
            inv = found[0]
            st = state[inv.id]
            line.invoice_id, line.invoice_number, line.invoice_date = inv.id, inv.number, inv.doc_date
            line.invoice_counterparty, line.invoice_amount = names.get(inv.counterparty_id, ""), inv.amount
            line.remaining = max(st.remaining, suppliers.ZERO)
            if cp is not None and cp.id != inv.counterparty_id:
                line.note = "Контрагент в системе другой"
        if line.paid_on is None:
            status = "no_date"
        elif line.paid_on > today:
            status = "future"
        elif found:
            if inv.id in used:
                status = "repeat"
            elif line.remaining <= 0:
                status = "paid"
                if st.debt > 0:
                    line.note = "Остаток уже в заявках на оплату"
            elif status == "ok" and line.amount is not None and line.amount != inv.amount:
                status = "amount"
            if status in SELECTABLE:
                used.add(inv.id)
        line.status = status
    return result


def apply(db: Session, organization_id: int, user, items: list[tuple[int, dt.date]],
          today: dt.date) -> suppliers.MarkResult:
    dates: dict[int, dt.date] = {}
    for invoice_id, paid_on in items:
        if paid_on > today:
            raise suppliers.SupplierError("Дата оплаты в будущем — такую накладную отметить нельзя")
        dates.setdefault(invoice_id, paid_on)
    return suppliers.mark_paid_dates(db, organization_id, user, dates)
