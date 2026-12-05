"""Приходные накладные поставщиков (docs/TZ.md, раздел 37, «Детали 29.1»). Загрузка и удаление — право проводить;
просмотр — право просмотра (кроме руководителей ЦФО и ЦФУ)."""

import datetime as dt
from decimal import Decimal

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Request, status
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
from app.services import journal, purchases, suppliers
from app.services.excel_import import ExcelError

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
