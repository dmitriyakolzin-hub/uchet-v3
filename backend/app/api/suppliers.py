"""Реестр накладных поставщиков (docs/TZ.md, раздел 24, «Детали 14.5»). Всё — право проводить (финансовый
менеджер, финансовый директор, администратор)."""

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from starlette.concurrency import run_in_threadpool

from app.api.access import get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.api.payment_requests import XLSX_TYPE, RequestOut, _out
from app.core.permissions import Perm
from app.models import Contract, Counterparty, LegalEntity, SupplierInvoice, SupplierInvoiceEvent, User
from app.services import calendar_paid, group_payments, suppliers
from app.services.excel_import import ExcelError
from app.services.payment_requests import STATUS_TITLES

router = APIRouter(prefix="/api", tags=["Платёжный календарь"])

MAX_UPLOAD = 20 * 1024 * 1024
Amount = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]


class PaymentRef(BaseModel):
    id: int
    number: int
    status: str
    status_title: str
    pay_date: dt.date
    amount: Decimal


class InvoiceOut(BaseModel):
    id: int
    contract_id: int | None = None
    kind: str
    number: str
    doc_date: dt.date
    due_date: dt.date
    overdue_days: int
    amount: Decimal
    paid: Decimal
    planned: Decimal
    remaining: Decimal
    paid_manually: Decimal
    paid_manually_on: dt.date | None
    payments: list[PaymentRef]


class SupplierGroup(BaseModel):
    legal_entity_id: int
    legal_entity_name: str
    counterparty_id: int
    counterparty_name: str
    group_name: str  # контрагент — юрлицо группы: оплата без согласования
    deferral_days: int | None
    debt_limit: Decimal | None
    debt: Decimal
    overdue: Decimal
    remaining: Decimal
    over_limit: bool
    invoices: list[InvoiceOut]


class InvoicesOut(BaseModel):
    groups: list[SupplierGroup]
    debt: Decimal
    overdue: Decimal
    remaining: Decimal


class ImportOut(BaseModel):
    rows: int
    created: int
    duplicates: int
    zero: int
    errors: list[tuple[int, str]]
    missing: list[tuple[str, int]]


class PlanIn(BaseModel):
    legal_entity_id: int
    counterparty_id: int
    pay_date: dt.date
    amount: Amount | None = None  # пусто — весь долг по выбранным накладным
    invoice_ids: Annotated[list[int], Field(max_length=2000)] = []
    bank_account_id: int | None = None


@router.get("/organizations/{organization_id}/supplier-invoices", response_model=InvoicesOut)
def list_invoices(organization_id: int, user: CurrentUser, db: DbSession, legal_entity_id: int | None = None,
                  counterparty_id: int | None = None, open_only: bool = True):
    """Накладные по юрлицу и контрагенту: срок оплаты, просрочка, оплачено, запланировано, остаток; лимит договора."""
    get_organization_for(db, user, organization_id, Perm.POST)
    today = dt.date.today()
    all_states = suppliers.states(db, suppliers.invoices_of(db, organization_id, legal_entity_id, counterparty_id))
    entities = {e.id: e for e in db.scalars(select(LegalEntity).where(LegalEntity.organization_id == organization_id))}
    groups: dict[tuple[int, int], list] = {}
    for st in all_states:
        if open_only and st.debt <= 0:
            continue
        groups.setdefault((st.invoice.legal_entity_id, st.invoice.counterparty_id), []).append(st)
    counterparties = {c.id: c for c in db.scalars(select(Counterparty).where(
        Counterparty.id.in_({k[1] for k in groups})))}
    contracts = {c.id: c for c in db.scalars(select(Contract).where(
        Contract.id.in_({st.invoice.contract_id for sts in groups.values() for st in sts if st.invoice.contract_id})))}
    result = []
    for (entity_id, cp_id), sts in groups.items():
        terms = [contracts[i] for i in {st.invoice.contract_id for st in sts} if i in contracts]
        limit = max((c.debt_limit for c in terms if c.debt_limit), default=None)
        deferral = terms[0].deferral_days if len(terms) == 1 else None
        debt = sum((st.debt for st in sts), Decimal("0.00"))
        group = group_payments.receiver_by_inn(db, organization_id, entity_id, counterparties[cp_id].inn)
        result.append(SupplierGroup(
            legal_entity_id=entity_id, legal_entity_name=entities[entity_id].short_name, counterparty_id=cp_id,
            counterparty_name=counterparties[cp_id].name, group_name=group.short_name if group else "",
            deferral_days=deferral, debt_limit=limit, debt=debt,
            overdue=sum((st.debt for st in sts if st.due < today), Decimal("0.00")),
            remaining=sum((st.remaining for st in sts), Decimal("0.00")),
            over_limit=limit is not None and debt > limit,
            invoices=[InvoiceOut(
                id=st.invoice.id, contract_id=st.invoice.contract_id, kind=st.invoice.kind, number=st.invoice.number, doc_date=st.invoice.doc_date,
                due_date=st.due, overdue_days=max(0, (today - st.due).days) if st.debt > 0 else 0,
                amount=st.invoice.amount, paid=st.paid, planned=st.planned, remaining=st.remaining,
                paid_manually=st.invoice.paid_manually, paid_manually_on=st.invoice.paid_manually_on,
                payments=[PaymentRef(id=r.id, number=r.number, status=r.status, status_title=STATUS_TITLES[r.status],
                                     pay_date=r.pay_date, amount=a) for r, a in st.requests])
                for st in sts]))
    result.sort(key=lambda g: (g.counterparty_name.lower(), g.legal_entity_name))
    return InvoicesOut(groups=result, debt=sum((g.debt for g in result), Decimal("0.00")),
                       overdue=sum((g.overdue for g in result), Decimal("0.00")),
                       remaining=sum((g.remaining for g in result), Decimal("0.00")))


@router.get("/organizations/{organization_id}/supplier-invoices/template.xlsx")
def invoices_template(organization_id: int, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.POST)
    return Response(suppliers.template(), media_type=XLSX_TYPE,
                    headers={"Content-Disposition": 'attachment; filename="supplier_invoices.xlsx"'})


@router.post("/organizations/{organization_id}/supplier-invoices/import", response_model=ImportOut)
async def import_invoices(organization_id: int, request: Request, user: CurrentUser, db: DbSession,
                          legal_entity_id: int | None = None):
    """Тело запроса — файл Excel; юрлицо-покупатель — параметр (или колонка «Юрлицо» в файле)."""
    raw = await request.body()
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, detail="Файл больше 20 МБ")

    def run():
        get_organization_for(db, user, organization_id, Perm.POST)
        try:
            result = suppliers.import_invoices(db, organization_id, user, raw, legal_entity_id)
        except (ExcelError, suppliers.SupplierError) as exc:
            db.rollback()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        db.commit()
        return ImportOut(**result.__dict__)

    return await run_in_threadpool(run)


class InvoiceIn(BaseModel):
    """Накладная вручную (финансовый менеджер, финансовый директор, администратор)."""

    legal_entity_id: int
    counterparty_id: int
    contract_id: int | None = None  # пусто — единственный договор поставщика с контрагентом (как при загрузке)
    kind: Literal["invoice", "advance"] = "invoice"
    number: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=50)]
    doc_date: dt.date
    amount: Amount


class InvoiceRow(BaseModel):
    id: int
    legal_entity_id: int
    counterparty_id: int
    contract_id: int | None
    kind: str
    number: str
    doc_date: dt.date
    amount: Decimal


def _invoice_row(inv: SupplierInvoice) -> InvoiceRow:
    return InvoiceRow(id=inv.id, legal_entity_id=inv.legal_entity_id, counterparty_id=inv.counterparty_id,
                      contract_id=inv.contract_id, kind=inv.kind, number=inv.number, doc_date=inv.doc_date,
                      amount=inv.amount)


def _apply_invoice(db, organization_id: int, inv: SupplierInvoice, body: InvoiceIn) -> None:
    entity = db.get(LegalEntity, body.legal_entity_id)
    cp = db.get(Counterparty, body.counterparty_id)
    if entity is None or entity.organization_id != organization_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Юрлицо не найдено в этой организации")
    if cp is None or cp.organization_id != organization_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Контрагент не найден в этой организации")
    contract_id = body.contract_id
    if contract_id is not None:
        contract = db.get(Contract, contract_id)
        if contract is None or contract.counterparty_id != cp.id or contract.legal_entity_id != entity.id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail="Договор — этого контрагента и этого юрлица")
    else:
        contract_id = suppliers._Lookup(db, organization_id).contract(entity.id, cp.id)
    if inv.id is not None:
        state = suppliers.states(db, [inv])[0]
        if body.amount < state.paid + state.planned:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail=f"Сумма меньше уже оплаченного и запланированного ({state.paid + state.planned:.2f})")
    for key, value in body.model_dump().items():
        setattr(inv, key, value)
    inv.contract_id = contract_id


@router.post("/organizations/{organization_id}/supplier-invoices", response_model=InvoiceRow, status_code=201)
def add_invoice(organization_id: int, body: InvoiceIn, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.POST)
    inv = SupplierInvoice(organization_id=organization_id, created_by=user.id)
    _apply_invoice(db, organization_id, inv, body)
    db.add(inv)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Такая накладная уже есть") from None
    return _invoice_row(inv)


@router.put("/supplier-invoices/{invoice_id}", response_model=InvoiceRow)
def update_invoice(invoice_id: int, body: InvoiceIn, user: CurrentUser, db: DbSession):
    """Поправить накладную вручную: сумма не меньше оплаченного и запланированного по ней."""
    inv = db.get(SupplierInvoice, invoice_id)
    if inv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена")
    try:
        get_organization_for(db, user, inv.organization_id, Perm.POST)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена") from None
        raise
    _apply_invoice(db, inv.organization_id, inv, body)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Такая накладная уже есть") from None
    return _invoice_row(inv)


@router.delete("/supplier-invoices/{invoice_id}", status_code=204)
def delete_invoice(invoice_id: int, user: CurrentUser, db: DbSession) -> Response:
    inv = db.get(SupplierInvoice, invoice_id)
    if inv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена")
    try:
        get_organization_for(db, user, inv.organization_id, Perm.POST)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена") from None
        raise
    if suppliers.states(db, [inv])[0].requests:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="По накладной есть заявки на оплату — сначала удалите или отклоните их")
    db.delete(inv)
    db.commit()
    return Response(status_code=204)


@router.post("/organizations/{organization_id}/supplier-payments", response_model=RequestOut, status_code=201)
def plan_payment(organization_id: int, body: PlanIn, user: CurrentUser, db: DbSession):
    """Запланировать оплату: заявка на дату оплаты, сумма — от старых накладных к новым (можно частично)."""
    get_organization_for(db, user, organization_id, Perm.POST)
    try:
        req = suppliers.plan_payment(db, organization_id, user, body.legal_entity_id, body.counterparty_id,
                                     body.pay_date, body.amount, body.invoice_ids or None, body.bank_account_id)
    except suppliers.SupplierError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    db.commit()
    db.refresh(req)
    return _out(db, [req], False, user)[0]


# --- Отметка «оплачено» без заявки (docs/TZ.md, раздел 37, «Детали 29.4»); только финансовый директор и
# администратор — право SUPERVISE («Детали 29.8») ---


class MarkPaidIn(BaseModel):
    paid_on: dt.date
    invoice_ids: Annotated[list[int], Field(max_length=5000)] = []
    through: dt.date | None = None  # все накладные с датой не позже
    legal_entity_id: int | None = None
    counterparty_id: int | None = None
    dry_run: bool = False


class MarkPaidOut(BaseModel):
    invoices: int
    amount: Decimal
    skipped: int
    dry_run: bool


class UnmarkIn(BaseModel):
    invoice_ids: Annotated[list[int], Field(min_length=1, max_length=5000)]


@router.post("/organizations/{organization_id}/supplier-invoices/mark-paid", response_model=MarkPaidOut)
def mark_paid(organization_id: int, body: MarkPaidIn, user: CurrentUser, db: DbSession):
    """Отметить накладные оплаченными без заявки: отмеченные или все до даты; dry_run — только посчитать."""
    get_organization_for(db, user, organization_id, Perm.SUPERVISE)
    try:
        r = suppliers.mark_paid(db, organization_id, user, body.paid_on, body.invoice_ids or None, body.through,
                                body.legal_entity_id, body.counterparty_id)
    except suppliers.SupplierError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    if body.dry_run:
        db.rollback()
    else:
        db.commit()
    return MarkPaidOut(invoices=r.invoices, amount=r.amount, skipped=r.skipped, dry_run=body.dry_run)


@router.post("/organizations/{organization_id}/supplier-invoices/unmark-paid")
def unmark_paid(organization_id: int, body: UnmarkIn, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.SUPERVISE)
    try:
        count = suppliers.unmark_paid(db, organization_id, body.invoice_ids, user)
    except suppliers.SupplierError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    db.commit()
    return {"invoices": count}


# --- Даты оплаты из платёжного календаря (docs/TZ.md, раздел 37, «Детали 29.7») ---


class CalendarLineOut(BaseModel):
    row: int
    kind: str | None
    number: str
    doc_date: dt.date | None
    counterparty: str
    amount: Decimal | None
    paid_on: dt.date | None
    status: str
    status_title: str
    note: str
    invoice_id: int | None
    invoice_number: str
    invoice_date: dt.date | None
    invoice_counterparty: str
    invoice_amount: Decimal | None
    remaining: Decimal | None
    checked: bool
    selectable: bool


class CalendarPreviewOut(BaseModel):
    lines: list[CalendarLineOut]
    counts: dict[str, int]
    titles: dict[str, str]


@router.post("/organizations/{organization_id}/supplier-invoices/calendar-paid/preview",
             response_model=CalendarPreviewOut)
async def calendar_paid_preview(organization_id: int, legal_entity_id: int, request: Request, user: CurrentUser,
                                db: DbSession):
    """Тело — файл платёжного календаря; ничего не записывает."""
    raw = await request.body()
    if len(raw) > MAX_UPLOAD:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, detail="Файл больше 20 МБ")

    def run():
        get_organization_for(db, user, organization_id, Perm.SUPERVISE)
        try:
            lines = calendar_paid.preview(db, organization_id, legal_entity_id, raw, dt.date.today())
        except (ExcelError, suppliers.SupplierError) as exc:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
        counts: dict[str, int] = {}
        out = []
        for line in lines:
            counts[line.status] = counts.get(line.status, 0) + 1
            out.append(CalendarLineOut(**line.__dict__, status_title=calendar_paid.STATUS_TITLES[line.status],
                                       checked=line.status in calendar_paid.CHECKED,
                                       selectable=line.status in calendar_paid.SELECTABLE))
        return CalendarPreviewOut(lines=out, counts=counts, titles=calendar_paid.STATUS_TITLES)

    return await run_in_threadpool(run)


class CalendarPaidItem(BaseModel):
    invoice_id: int
    paid_on: dt.date


class CalendarPaidIn(BaseModel):
    items: Annotated[list[CalendarPaidItem], Field(min_length=1, max_length=suppliers.MAX_ROWS)]


@router.post("/organizations/{organization_id}/supplier-invoices/calendar-paid", response_model=MarkPaidOut)
def calendar_paid_apply(organization_id: int, body: CalendarPaidIn, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.SUPERVISE)
    try:
        r = calendar_paid.apply(db, organization_id, user, [(i.invoice_id, i.paid_on) for i in body.items],
                                dt.date.today())
    except suppliers.SupplierError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    db.commit()
    return MarkPaidOut(invoices=r.invoices, amount=r.amount, skipped=r.skipped, dry_run=False)


# --- Дата оплаты вручную и история отметок (docs/TZ.md, раздел 37, «Детали 29.8») ---


class PaidDateIn(BaseModel):
    paid_on: dt.date


def _invoice_for(db, user, invoice_id: int, perm: Perm) -> SupplierInvoice:
    inv = db.get(SupplierInvoice, invoice_id)
    if inv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена")
    try:
        get_organization_for(db, user, inv.organization_id, perm)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Накладная не найдена") from None
        raise
    return inv


@router.post("/supplier-invoices/{invoice_id}/paid-date", response_model=MarkPaidOut)
def set_paid_date(invoice_id: int, body: PaidDateIn, user: CurrentUser, db: DbSession):
    """Поставить или поменять дату оплаты накладной вручную — только финансовый директор и администратор."""
    inv = _invoice_for(db, user, invoice_id, Perm.SUPERVISE)
    try:
        r = suppliers.set_paid_date(db, inv.organization_id, user, inv.id, body.paid_on, dt.date.today())
    except suppliers.SupplierError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    db.commit()
    return MarkPaidOut(invoices=r.invoices, amount=r.amount, skipped=r.skipped, dry_run=False)


class InvoiceEventOut(BaseModel):
    action: str
    details: str
    user_name: str
    created_at: dt.datetime


@router.get("/supplier-invoices/{invoice_id}/events", response_model=list[InvoiceEventOut])
def invoice_events(invoice_id: int, user: CurrentUser, db: DbSession):
    _invoice_for(db, user, invoice_id, Perm.POST)
    rows = db.execute(select(SupplierInvoiceEvent, User.full_name)
                      .outerjoin(User, User.id == SupplierInvoiceEvent.created_by)
                      .where(SupplierInvoiceEvent.invoice_id == invoice_id)
                      .order_by(SupplierInvoiceEvent.created_at, SupplierInvoiceEvent.id)).all()
    return [InvoiceEventOut(action=e.action, details=e.details, user_name=name or "", created_at=e.created_at)
            for e, name in rows]
