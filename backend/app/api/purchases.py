"""Приходные накладные поставщиков (docs/TZ.md, раздел 37, «Детали 29.1»). Загрузка и удаление — право проводить;
просмотр — право просмотра (кроме руководителей ЦФО и ЦФУ)."""

import datetime as dt
from decimal import Decimal

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from starlette.concurrency import run_in_threadpool

from app.api.access import forbid_scoped, get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import (
    Counterparty,
    LegalEntity,
    Nomenclature,
    Operation,
    PurchaseReceipt,
    PurchaseReceiptLine,
    SupplierInvoice,
    Unit,
    Warehouse,
)
from app.services import journal, purchase_report, purchases, report_xlsx, supplier_match, suppliers
from app.services.excel_import import XLSX_TYPE, ExcelError
from app.services.report_xlsx import XlsxColumn

router = APIRouter(prefix="/api", tags=["Закупки"])

MAX_UPLOAD = 20 * 1024 * 1024
LIST_LIMIT = 5000


class AccountOption(BaseModel):
    id: int
    code: str
    name: str


class ImportOut(BaseModel):
    dry_run: bool
    rows: int
    documents: int
    created: int
    updated: int
    unchanged: int
    lines: int
    zero_lines: int
    amount: Decimal
    new_counterparties: list[str]
    new_items: list[str]
    new_warehouses: list[str]
    new_units: list[str]
    invoices_created: int
    invoices_linked: int
    operations: int
    posted: int
    not_posted: list[tuple[str, str]]
    errors: list[tuple[int, str]]


class MonthOut(BaseModel):
    month: str
    documents: int
    rows: int
    amount: Decimal


class ScanOut(BaseModel):
    months: list[MonthOut]
    rows: int
    errors: list[tuple[int, str]]


class ReceiptOut(BaseModel):
    id: int
    legal_entity_id: int
    legal_entity_name: str
    counterparty_id: int
    counterparty_name: str
    number: str
    doc_date: dt.date
    in_number: str | None
    in_date: dt.date | None
    tax_invoice: str | None
    amount: Decimal
    vat: Decimal
    lines: int
    operation_id: int | None
    operation_number: int | None
    operation_status: str | None
    supplier_invoice_id: int | None


class LineOut(BaseModel):
    id: int
    line_no: int
    nomenclature_id: int
    nomenclature_name: str
    article: str
    unit: str
    warehouse_id: int
    warehouse_name: str
    quantity: Decimal
    amount: Decimal
    vat: Decimal
    price: Decimal | None
    file_price: Decimal | None
    supplier_item: str | None
    tare: str | None
    tare_quantity: Decimal | None


class ReceiptDetailOut(ReceiptOut):
    items: list[LineOut]


class ReceiptsOut(BaseModel):
    receipts: list[ReceiptOut]
    total: int
    amount: Decimal
    truncated: bool


def _viewer(db, user, organization_id: int):
    org = get_organization_for(db, user, organization_id, Perm.VIEW)
    forbid_scoped(db, user, organization_id)
    return org


def _editor(db, user, organization_id: int):
    org = get_organization_for(db, user, organization_id, Perm.POST)
    forbid_scoped(db, user, organization_id)
    return org


@router.get("/organizations/{organization_id}/purchase-receipts/supplier-match.xlsx")
def supplier_match_xlsx(organization_id: int, user: CurrentUser, db: DbSession, legal_entity_id: int | None = None):
    """Сопоставление поставщиков (docs/TZ.md, раздел 37, «Детали 29.5»): поставщики из накладных и из оплат."""
    _editor(db, user, organization_id)
    if legal_entity_id:
        entity = db.get(LegalEntity, legal_entity_id)
        if entity is None or entity.organization_id != organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Юрлицо не найдено")
    raw = supplier_match.workbook(supplier_match.collect(db, organization_id, legal_entity_id))
    return Response(raw, media_type=XLSX_TYPE,
                    headers={"Content-Disposition": 'attachment; filename="supplier_match.xlsx"'})


@router.get("/organizations/{organization_id}/purchase-receipts/accounts", response_model=list[AccountOption])
def receipt_accounts(organization_id: int, user: CurrentUser, db: DbSession):
    """Счета, на которые можно приходовать накладные (10, 41…)."""
    _editor(db, user, organization_id)
    return [AccountOption(id=a.id, code=a.code, name=a.name) for a in purchases.stock_accounts(db)]


async def _body(request: Request) -> bytes:
    raw = await request.body()
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, detail="Файл больше 20 МБ")
    return raw


@router.post("/organizations/{organization_id}/purchase-receipts/scan", response_model=ScanOut)
async def scan_receipts(organization_id: int, request: Request, user: CurrentUser, db: DbSession):
    """Тело запроса — файл Excel: какие месяцы в нём есть (загрузка идёт по месяцам)."""
    raw = await _body(request)

    def run():
        _editor(db, user, organization_id)
        try:
            months, rows, errors = purchases.scan(raw)
        except ExcelError as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        return ScanOut(months=[MonthOut(**m.__dict__) for m in months], rows=rows, errors=errors)

    return await run_in_threadpool(run)


@router.post("/organizations/{organization_id}/purchase-receipts/import", response_model=ImportOut)
async def import_receipts(organization_id: int, request: Request, user: CurrentUser, db: DbSession,
                          legal_entity_id: int, account_id: int | None = None, post: bool = False,
                          dry_run: bool = True, month: Annotated[str | None, Query(pattern=r"^\d{4}-\d{2}$")] = None):
    """Тело запроса — файл Excel. dry_run (по умолчанию) — только проверка: ничего не сохраняется.
    month (ГГГГ-ММ) — только накладные этого месяца: большой файл загружается по месяцам."""
    raw = await _body(request)

    def run():
        _editor(db, user, organization_id)
        try:
            result = purchases.import_receipts(db, organization_id, user, raw, legal_entity_id, account_id, post,
                                               dry_run, month)
        except (ExcelError, purchases.PurchaseError) as exc:
            db.rollback()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        if dry_run:
            db.rollback()
        else:
            db.commit()
        return ImportOut(dry_run=dry_run, **result.__dict__)

    return await run_in_threadpool(run)


def _out(r: PurchaseReceipt, entities, cps, ops, lines: int) -> ReceiptOut:
    op = ops.get(r.operation_id)
    return ReceiptOut(
        id=r.id, legal_entity_id=r.legal_entity_id, legal_entity_name=entities.get(r.legal_entity_id, ""),
        counterparty_id=r.counterparty_id, counterparty_name=cps.get(r.counterparty_id, ""), number=r.number,
        doc_date=r.doc_date, in_number=r.in_number, in_date=r.in_date, tax_invoice=r.tax_invoice, amount=r.amount,
        vat=r.vat, lines=lines, operation_id=op.id if op else None, operation_number=op.number if op else None,
        operation_status=op.status if op else None, supplier_invoice_id=r.supplier_invoice_id)


def _names(db, organization_id: int, receipts: list[PurchaseReceipt]):
    entities = dict(db.execute(select(LegalEntity.id, LegalEntity.short_name).where(
        LegalEntity.organization_id == organization_id)).all())
    cps = dict(db.execute(select(Counterparty.id, Counterparty.name).where(
        Counterparty.id.in_({r.counterparty_id for r in receipts}))).all())
    ops = {o.id: o for o in db.scalars(select(Operation).where(
        Operation.id.in_({r.operation_id for r in receipts if r.operation_id})))}
    return entities, cps, ops


@router.get("/organizations/{organization_id}/purchase-receipts", response_model=ReceiptsOut)
def list_receipts(organization_id: int, user: CurrentUser, db: DbSession, date_from: dt.date | None = None,
                  date_to: dt.date | None = None, legal_entity_id: int | None = None,
                  counterparty_id: int | None = None, nomenclature_id: int | None = None, q: str = ""):
    _viewer(db, user, organization_id)
    query = select(PurchaseReceipt).where(PurchaseReceipt.organization_id == organization_id)
    if date_from:
        query = query.where(PurchaseReceipt.doc_date >= date_from)
    if date_to:
        query = query.where(PurchaseReceipt.doc_date <= date_to)
    if legal_entity_id:
        query = query.where(PurchaseReceipt.legal_entity_id == legal_entity_id)
    if counterparty_id:
        query = query.where(PurchaseReceipt.counterparty_id == counterparty_id)
    if nomenclature_id:
        query = query.where(PurchaseReceipt.id.in_(select(PurchaseReceiptLine.receipt_id).where(
            PurchaseReceiptLine.nomenclature_id == nomenclature_id)))
    if q.strip():
        like = f"%{q.strip()}%"
        query = query.where(or_(PurchaseReceipt.number.ilike(like), PurchaseReceipt.in_number.ilike(like),
                                PurchaseReceipt.counterparty_id.in_(select(Counterparty.id).where(
                                    Counterparty.organization_id == organization_id, Counterparty.name.ilike(like)))))
    sub = query.subquery()
    total, amount = db.execute(select(func.count(), func.coalesce(func.sum(sub.c.amount), 0))).one()
    receipts = list(db.scalars(query.order_by(PurchaseReceipt.doc_date.desc(), PurchaseReceipt.id.desc())
                               .limit(LIST_LIMIT)))
    counts = dict(db.execute(select(PurchaseReceiptLine.receipt_id, func.count()).where(
        PurchaseReceiptLine.receipt_id.in_([r.id for r in receipts])).group_by(PurchaseReceiptLine.receipt_id)).all())
    entities, cps, ops = _names(db, organization_id, receipts)
    return ReceiptsOut(receipts=[_out(r, entities, cps, ops, counts.get(r.id, 0)) for r in receipts], total=total,
                       amount=Decimal(amount), truncated=total > len(receipts))


def _receipt(db, user, receipt_id: int, editor: bool = False) -> PurchaseReceipt:
    receipt = db.get(PurchaseReceipt, receipt_id)
    if receipt is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена")
    (_editor if editor else _viewer)(db, user, receipt.organization_id)
    return receipt


@router.get("/purchase-receipts/{receipt_id}", response_model=ReceiptDetailOut)
def get_receipt(receipt_id: int, user: CurrentUser, db: DbSession):
    receipt = _receipt(db, user, receipt_id)
    entities, cps, ops = _names(db, receipt.organization_id, [receipt])
    items = {n.id: n for n in db.scalars(select(Nomenclature).where(
        Nomenclature.id.in_({x.nomenclature_id for x in receipt.lines})))}
    units = dict(db.execute(select(Unit.id, Unit.short_name)).all())
    warehouses = dict(db.execute(select(Warehouse.id, Warehouse.name).where(
        Warehouse.organization_id == receipt.organization_id)).all())
    base = _out(receipt, entities, cps, ops, len(receipt.lines))
    return ReceiptDetailOut(**base.model_dump(), items=[LineOut(
        id=x.id, line_no=x.line_no, nomenclature_id=x.nomenclature_id, nomenclature_name=items[x.nomenclature_id].name,
        article=items[x.nomenclature_id].article, unit=units.get(items[x.nomenclature_id].unit_id, ""),
        warehouse_id=x.warehouse_id, warehouse_name=warehouses.get(x.warehouse_id, ""), quantity=x.quantity,
        amount=x.amount, vat=x.vat, price=x.price, file_price=x.file_price, supplier_item=x.supplier_item, tare=x.tare,
        tare_quantity=x.tare_quantity) for x in receipt.lines])


@router.delete("/purchase-receipts/{receipt_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_receipt(receipt_id: int, user: CurrentUser, db: DbSession):
    """Удалить накладную: черновик операции удаляется, проведённую — сначала вернуть в черновик; накладная в календаре
    удаляется, если по ней нет оплат и заявок."""
    receipt = _receipt(db, user, receipt_id, editor=True)
    op = db.get(Operation, receipt.operation_id) if receipt.operation_id else None
    if op is not None and op.status == "posted":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail=f"Операция журнала № {op.number} проведена — сначала верните её в черновик")
    inv = db.get(SupplierInvoice, receipt.supplier_invoice_id) if receipt.supplier_invoice_id else None
    if inv is not None and not purchases.owns_invoice(receipt, inv):
        inv = None  # привязанная накладная реестра «ПОСТАВЩИКИ» остаётся
    if inv is not None:
        state = suppliers.states(db, [inv])[0]
        if state.paid + state.planned > 0:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail="По накладной в платёжном календаре есть оплаты или заявки — сначала уберите их")
    try:
        db.delete(receipt)
        if op is not None and op.status == "draft":
            db.delete(op)
        if inv is not None:
            db.delete(inv)
        db.commit()
    except journal.JournalError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None


# --- «Закупки → Товары» (docs/TZ.md, раздел 37, «Детали 29.2») ---


class CellOut(BaseModel):
    quantity: Decimal
    amount: Decimal
    price: Decimal | None
    base: Decimal | None
    dev: Decimal | None
    anomaly: bool


class ItemRowOut(BaseModel):
    key: str
    parent: str | None
    kind: str
    name: str
    article: str
    unit: str
    nomenclature_id: int | None
    counterparty_id: int | None
    quantity: Decimal | None
    amount: Decimal
    avg_price: Decimal | None
    min_price: Decimal | None
    max_price: Decimal | None
    last_price: Decimal | None
    last_date: dt.date | None
    receipts: int
    suppliers: int
    supplier: str
    months: dict[str, CellOut]


class ItemsOut(BaseModel):
    months: list[str]
    rows: list[ItemRowOut]
    amount: Decimal
    lines: int


class DetailLineOut(BaseModel):
    receipt_id: int
    number: str
    doc_date: dt.date
    counterparty_name: str
    warehouse_name: str
    quantity: Decimal
    price: Decimal | None
    amount: Decimal
    base: Decimal | None
    dev: Decimal | None
    anomaly: bool


class ItemDetailOut(BaseModel):
    nomenclature_id: int
    name: str
    article: str
    unit: str
    months: list[str]
    total: ItemRowOut
    suppliers: list[ItemRowOut]
    lines: list[DetailLineOut]


def _report_filter(db, user, organization_id: int, date_from: dt.date | None, date_to: dt.date | None,
                   legal_entity_id: int | None, counterparty_id: int | None, warehouse_id: int | None,
                   q: str) -> purchase_report.Filter:
    _viewer(db, user, organization_id)
    today = dt.date.today()
    date_from = date_from or today.replace(month=1, day=1)
    date_to = date_to or today.replace(month=12, day=31)
    if date_to < date_from:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Конец периода раньше начала")
    if (date_to.year - date_from.year) * 12 + date_to.month - date_from.month >= 36:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Период — не больше 36 месяцев")
    return purchase_report.Filter(organization_id, date_from, date_to, legal_entity_id, counterparty_id, warehouse_id,
                                  q=q)


def _row_out(r: purchase_report.Row) -> ItemRowOut:
    return ItemRowOut(**{**r.__dict__, "months": {m: CellOut(**c.__dict__) for m, c in r.months.items()}})


GroupParam = Annotated[str, Query(pattern="^(item|supplier|warehouse)$")]
# порог аномалии цены, % (шаг 29.3; по умолчанию 15)
ThresholdParam = Annotated[Decimal, Query(gt=0, le=1000)]


@router.get("/organizations/{organization_id}/purchases/items", response_model=ItemsOut)
def purchase_items(organization_id: int, user: CurrentUser, db: DbSession, date_from: dt.date | None = None,
                   date_to: dt.date | None = None, legal_entity_id: int | None = None,
                   counterparty_id: int | None = None, warehouse_id: int | None = None, q: str = "",
                   group: GroupParam = "item", threshold: ThresholdParam = purchase_report.DEFAULT_THRESHOLD):
    f = _report_filter(db, user, organization_id, date_from, date_to, legal_entity_id, counterparty_id, warehouse_id, q)
    result = purchase_report.items(db, f, group, threshold)
    return ItemsOut(months=result.months, rows=[_row_out(r) for r in result.rows], amount=result.amount,
                    lines=result.lines)


@router.get("/organizations/{organization_id}/purchases/items.xlsx")
def purchase_items_xlsx(organization_id: int, user: CurrentUser, db: DbSession, date_from: dt.date | None = None,
                        date_to: dt.date | None = None, legal_entity_id: int | None = None,
                        counterparty_id: int | None = None, warehouse_id: int | None = None, q: str = "",
                        group: GroupParam = "item", value: Annotated[str, Query(pattern="^(price|quantity|amount)$")] = "price"):
    f = _report_filter(db, user, organization_id, date_from, date_to, legal_entity_id, counterparty_id, warehouse_id, q)
    result = purchase_report.items(db, f, group)
    titles = {"price": "цена", "quantity": "кол-во", "amount": "сумма"}
    columns = [XlsxColumn("Товар / поставщик", 44), XlsxColumn("Код", 10), XlsxColumn("Ед.", 6),
               XlsxColumn("Количество", 14, quantity=True), XlsxColumn("Сумма", 16, money=True),
               XlsxColumn("Средняя цена", 14, money=True), XlsxColumn("Мин. цена", 12, money=True),
               XlsxColumn("Макс. цена", 12, money=True), XlsxColumn("Последняя цена", 14, money=True),
               *[XlsxColumn(f"{m[5:7]}.{m[:4]} {titles[value]}", 13, money=value != "quantity",
                            quantity=value == "quantity") for m in result.months]]
    def cell(r, m):
        c = r.months.get(m)
        return None if c is None else c.price if value == "price" else c.quantity if value == "quantity" else c.amount
    rows = [(1 if r.parent else 0, [r.name, r.article, r.unit, r.quantity, r.amount, r.avg_price, r.min_price,
                                    r.max_price, r.last_price, *[cell(r, m) for m in result.months]], not r.parent)
            for r in result.rows]
    raw = report_xlsx.build("Закупки: товары", f"{f.date_from:%d.%m.%Y} — {f.date_to:%d.%m.%Y}", columns, rows,
                            ["Итого", "", "", None, result.amount, *[None] * (4 + len(result.months))])
    return Response(raw, media_type=XLSX_TYPE, headers={"Content-Disposition": 'attachment; filename="purchases.xlsx"'})


@router.get("/organizations/{organization_id}/purchases/items/{nomenclature_id}", response_model=ItemDetailOut)
def purchase_item(organization_id: int, nomenclature_id: int, user: CurrentUser, db: DbSession,
                  date_from: dt.date | None = None, date_to: dt.date | None = None,
                  legal_entity_id: int | None = None, warehouse_id: int | None = None,
                  threshold: ThresholdParam = purchase_report.DEFAULT_THRESHOLD):
    f = _report_filter(db, user, organization_id, date_from, date_to, legal_entity_id, None, warehouse_id, "")
    item = db.get(Nomenclature, nomenclature_id)
    if item is None or item.organization_id != organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Товар не найден")
    d = purchase_report.item_detail(db, f, nomenclature_id, threshold)
    return ItemDetailOut(nomenclature_id=d.nomenclature_id, name=d.name, article=d.article, unit=d.unit,
                         months=d.months, total=_row_out(d.total),
                         suppliers=[_row_out(r) for r in d.suppliers],
                         lines=[DetailLineOut(**x) for x in d.lines])


# --- Аномалии цен (docs/TZ.md, раздел 37, «Детали 29.3») ---


class AnomalyOut(BaseModel):
    receipt_id: int
    number: str
    doc_date: dt.date
    counterparty_id: int
    counterparty_name: str
    nomenclature_id: int
    name: str
    article: str
    unit: str
    quantity: Decimal
    price: Decimal
    base: Decimal
    dev: Decimal
    overpay: Decimal


class AnomaliesOut(BaseModel):
    anomalies: list[AnomalyOut]
    threshold: Decimal
    overpay: Decimal  # итог переплат (только рост цены)
    savings: Decimal  # итог экономии (снижение цены), со знаком минус


@router.get("/organizations/{organization_id}/purchases/anomalies", response_model=AnomaliesOut)
def purchase_anomalies(organization_id: int, user: CurrentUser, db: DbSession, date_from: dt.date | None = None,
                       date_to: dt.date | None = None, legal_entity_id: int | None = None,
                       counterparty_id: int | None = None, warehouse_id: int | None = None, q: str = "",
                       threshold: ThresholdParam = purchase_report.DEFAULT_THRESHOLD):
    f = _report_filter(db, user, organization_id, date_from, date_to, legal_entity_id, counterparty_id, warehouse_id, q)
    found = purchase_report.anomalies(db, f, threshold)
    return AnomaliesOut(anomalies=[AnomalyOut(**a.__dict__) for a in found], threshold=threshold,
                        overpay=sum((a.overpay for a in found if a.overpay > 0), Decimal("0")),
                        savings=sum((a.overpay for a in found if a.overpay < 0), Decimal("0")))
