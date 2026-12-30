"""Действия канбана имущества и файлы коммерческих предложений / договоров."""
import datetime as dt
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.api.asset_requests import DecisionIn, FILE_TYPES, MAX_FILE_BYTES, Money, Scope, _request, _run, _save, _out
from app.api.deps import CurrentUser, DbSession
from app.models import AssetRequest, Contract, Counterparty, Currency, PaymentRequest, User
from app.schemas.reference import ContractOut, CounterpartyCreate, CounterpartyOut
from app.models.asset import AssetRequestDocument, AssetRequestOffer, AssetRequestPaymentPlan
from app.services import asset_procurement as flow, asset_requests as assets, asset_payment_plan
from app.services import asset_bank_allocation, leasing

router = APIRouter(prefix="/api", tags=["Имущество"])
Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)]
Reason = Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class CeoIn(BaseModel):
    decision: Literal["selection", "waiting", "trash", "rejected", "resume"]
    employee_id: int | None = None
    comment: Reason = ""


class OfferIn(BaseModel):
    supplier_name: Name
    counterparty_id: int | None = None
    model_name: Name
    unit_price: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
    payment_terms: Text = ""
    delivery_terms: Text = ""
    comment: Text = ""


class ReviewIn(BaseModel):
    decision: Literal["approve", "selection", "waiting", "rejected", "trash"]
    offer_id: int | None = None
    comment: Reason = ""


class PlanIn(BaseModel):
    id: int | None = None
    pay_date: dt.date
    amount: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]
    comment: Reason = ""


class LeaseChangeIn(BaseModel):
    lease_payment: Money
    lease_months: Annotated[int, Field(ge=1, le=leasing.MAX_MONTHS)]
    pay_date: dt.date
    confirmed_lease_count: int = 0


class PlanningIn(BaseModel):
    expected_on: dt.date | None = None
    payment_plan: Annotated[list[PlanIn], Field(max_length=120)] | None = None
    lease: LeaseChangeIn | None = None


class FinanceIn(DecisionIn):
    confirmed_lease_count: int = 0
    funding_source: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]
    payment_plan: Annotated[list[PlanIn], Field(max_length=120)] | None = None
    project_id: int | None = None


class HoldIn(BaseModel):
    decision: Literal["waiting", "rejected", "financing"]
    comment: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1000)]


class CommentIn(BaseModel):
    comment: Text = ""


class LegalContractIn(BaseModel):
    contract_id: int | None = None


class LegalApprovalIn(CommentIn):
    contract_id: int | None = None


class NewContractIn(BaseModel):
    number: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]
    contract_date: dt.date | None = None
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""
    currency_id: int


class StageIn(BaseModel):
    stage: Literal["draft", "ceo_review", "selection", "offer_review", "financing", "legal_review",
                   "ordered", "shipped", "delivered", "waiting", "trash", "rejected"]
    comment: Reason = ""
    on: dt.date | None = None


class BulkStageIn(StageIn):
    ids: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=1, max_length=200)]


class GroupContractIn(NewContractIn):
    kind: Literal["supplier", "leasing"]
    legal_entity_id: int
    counterparty_id: int


class BulkContractIn(BaseModel):
    ids: Annotated[list[Annotated[int, Field(gt=0)]], Field(min_length=2, max_length=200)]
    contract_id: int | None = None
    new_contract: GroupContractIn | None = None
    replacements: dict[int, int] = Field(default_factory=dict, max_length=200)


class AllocationPart(BaseModel):
    plan_id: int
    amount: Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]


class AllocationIn(BaseModel):
    operation_number: Annotated[int, Field(gt=0)]
    parts: Annotated[list[AllocationPart], Field(min_length=1, max_length=120)]


def finance_scope(db, user, org_id):
    scope = Scope(db, user, org_id)
    from app.core.permissions import Perm
    if Perm.SUPERVISE not in scope.perms:
        raise HTTPException(403, detail="Распределение платежа выполняет CFO")
    return scope


@router.get("/organizations/{org_id}/asset-payment-allocation")
def allocation_preview(org_id: int, operation_number: int, user: CurrentUser, db: DbSession):
    finance_scope(db, user, org_id)
    op, amount, used, cps, projects, banks = _run(db, lambda: asset_bank_allocation.bank_payment(db, org_id, operation_number))
    rows = db.execute(select(AssetRequestPaymentPlan, PaymentRequest, AssetRequest)
        .join(PaymentRequest, PaymentRequest.id == AssetRequestPaymentPlan.payment_request_id)
        .join(AssetRequest, AssetRequest.id == AssetRequestPaymentPlan.request_id)
        .where(AssetRequest.organization_id == org_id, PaymentRequest.status == "approved",
               PaymentRequest.legal_entity_id == op.legal_entity_id, PaymentRequest.counterparty_id.in_(cps))
        .order_by(AssetRequest.number, AssetRequestPaymentPlan.pay_date)).all()
    return {"operation_number":op.number,"paid_on":op.op_date,"description":op.description,
        "amount":str(amount),"allocated":str(used),"remaining":str(amount-used),
        "plans":[{"plan_id":p.id,"request_id":r.id,"request_number":r.number,"name":r.name,
                  "pay_date":p.pay_date,"amount":str(p.amount),"project_id":r.project_id} for p,pay,r in rows
                 if (not projects or r.project_id in projects) and (not pay.bank_account_id or pay.bank_account_id in banks)]}


@router.post("/organizations/{org_id}/asset-payment-allocation")
def allocation(org_id: int, body: AllocationIn, user: CurrentUser, db: DbSession):
    finance_scope(db, user, org_id)
    result = _run(db, lambda: asset_bank_allocation.allocate(db, org_id, user, body.operation_number,
                                                           [p.model_dump() for p in body.parts]))
    db.commit()
    return result


def locked(db, user, request_id):
    req, scope = _request(db, user, request_id)
    db.refresh(req, with_for_update=True)
    if not req.workflow_stage:
        raise HTTPException(422, detail="Заявка относится к прежнему маршруту")
    if not scope.visible(req):
        raise HTTPException(404, detail="Заявка не найдена")
    return req, scope


@router.get("/asset-requests/{request_id}/workflow")
def detail(request_id: int, user: CurrentUser, db: DbSession):
    req, scope = _request(db, user, request_id)
    offers = list(db.scalars(select(AssetRequestOffer).where(AssetRequestOffer.request_id == req.id)
                             .order_by(AssetRequestOffer.id)))
    files = list(db.scalars(select(AssetRequestDocument).where(AssetRequestDocument.request_id == req.id)
                            .order_by(AssetRequestDocument.id)))
    def person(user_id):
        u = db.get(User, user_id) if user_id else None
        return (u.full_name or u.login) if u else ""
    contract = db.get(Contract, req.contract_id) if req.contract_id and req.purchase_kind == "leasing" else None
    return {"stage": req.workflow_stage, "stages": flow.STAGES, "resume_stage": req.resume_stage,
        "lease_contract": ContractOut.model_validate(contract) if contract else None,
        "lease_request_count": leasing.lease_request_count(db, req),
        "payment_plan": asset_payment_plan.view(db,req),
        "permissions": flow.permissions(scope, req), "funding_source": req.funding_source,
        "legal_by": person(req.legal_approved_by), "legal_at": req.legal_approved_at,
        "legal_comment": req.legal_comment, "financing_by": person(req.financing_by),
        "financing_at": req.financing_at, "offer_approved_by": person(req.offer_approved_by),
        "offer_approved_at": req.offer_approved_at, "selected_offer_id": req.selected_offer_id,
        "offers": [{"id": o.id, "supplier_name": o.supplier_name, "counterparty_id": o.counterparty_id,
             "model_name": o.model_name, "unit_price": str(o.unit_price), "total": str(o.unit_price * req.quantity),
             "payment_terms": o.payment_terms, "delivery_terms": o.delivery_terms, "comment": o.comment,
             "rejected": o.rejected, "selected": o.id == req.selected_offer_id} for o in offers],
        "files": [{"id": f.id, "offer_id": f.offer_id, "kind": f.kind, "filename": f.filename,
                   "size": f.size} for f in files]}


@router.post("/asset-requests/{request_id}/workflow/ceo")
def ceo(request_id: int, body: CeoIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.ceo_decision(db, req, scope, body.decision, body.employee_id, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/offers", status_code=201)
def add_offer(request_id: int, body: OfferIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    item = _run(db, lambda: flow.add_offer(db, req, scope, body.model_dump()))
    offer_id = item.id
    _save(db, req, scope)
    return {"id": offer_id}


@router.post("/asset-requests/{request_id}/workflow/submit-offers")
def submit_offers(request_id: int, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.submit_offers(db, req, scope))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/review-offer")
def review(request_id: int, body: ReviewIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.review_offer(db, req, scope, body.decision, body.offer_id, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/finance")
def finance(request_id: int, body: FinanceIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    data = body.model_dump()
    if "project_id" not in body.model_fields_set:
        data.pop("project_id")
    if "contract_id" not in body.model_fields_set:
        data.pop("contract_id")
    _run(db, lambda: flow.finance(db, req, scope, data))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/hold")
def hold(request_id: int, body: HoldIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    if req.workflow_stage == "financing" and body.decision == "financing":
        raise HTTPException(422, detail="Выберите ожидание или отказ")
    _run(db, lambda: flow.hold(db, req, scope, body.decision, body.comment))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/planning")
def planning(request_id: int, body: PlanningIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    if not flow.permissions(scope, req)["cfo"]:
        raise HTTPException(403, detail="План оплат изменяет CFO")
    if req.workflow_stage in ("trash", "rejected"):
        raise HTTPException(422, detail="Сначала верните заявку в работу")
    def save():
        if "expected_on" in body.model_fields_set:
            req.expected_on = body.expected_on
        if body.lease is not None:
            if body.payment_plan is not None:
                raise flow.WorkflowError("У лизинга единый график договора")
            leasing.revise_lease(db, req, user, **body.lease.model_dump())
        if body.payment_plan is not None:
            if req.price is None:
                raise flow.WorkflowError("Сначала утвердите стоимость и финансирование")
            asset_payment_plan.save(db, req, [p.model_dump() for p in body.payment_plan], user)
            if req.workflow_stage in ("ordered", "shipped", "delivered", "received"):
                assets.create_payments(db, req, user)
        assets.event(db, req, user, "planning", "Уточнены срок поставки и план оплат")
    _run(db, save)
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/legal-approve")
def legal_approve(request_id: int, body: LegalApprovalIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    def approve():
        if "contract_id" in body.model_fields_set:
            flow.legal_contract(db, req, scope, body.contract_id)
        flow.legal_approve(db, req, scope, body.comment)
    _run(db, approve)
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/return")
def return_stage(request_id: int, body: StageIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.return_stage(db, req, scope, body.stage, body.comment))
    return _save(db, req, scope)


def _bulk_rows(db, scope, org_id, ids):
    if len(set(ids)) != len(ids):
        raise HTTPException(422, detail="Заявка указана повторно")
    rows = list(db.scalars(select(AssetRequest).where(AssetRequest.organization_id == org_id,
        AssetRequest.id.in_(ids)).order_by(AssetRequest.id).with_for_update().execution_options(populate_existing=True)))
    if len(rows) != len(ids) or any(not scope.visible(r) for r in rows):
        raise HTTPException(404, detail="Часть заявок не найдена в этой организации")
    return rows


@router.post("/organizations/{org_id}/asset-requests/workflow/bulk-contract")
def bulk_contract(org_id: int, body: BulkContractIn, user: CurrentUser, db: DbSession):
    scope = Scope(db, user, org_id)
    if not flow.can_group_contracts(scope):
        raise HTTPException(403, detail="Собрать заявки в договор могут CFO, администратор и юридическая служба")
    if (body.contract_id is None) == (body.new_contract is None):
        raise HTTPException(422, detail="Выберите существующий договор или заполните новый")
    rows = _bulk_rows(db, scope, org_id, body.ids)
    try:
        contract, changed = _run(db, lambda: flow.bulk_contract(db, rows, scope, body.contract_id,
            body.new_contract.model_dump() if body.new_contract else None, body.replacements))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, detail="Не удалось сохранить договор. Обновите список и повторите") from None
    return {"changed": changed, "contract": ContractOut.model_validate(contract)}


@router.post("/organizations/{org_id}/asset-requests/workflow/bulk-stage")
def bulk_stage(org_id: int, body: BulkStageIn, user: CurrentUser, db: DbSession):
    scope = Scope(db, user, org_id)
    if not (user.is_admin or scope.workflow_role == "ceo"):
        raise HTTPException(403, detail="Массовая смена этапа доступна администратору и CEO")
    rows = _bulk_rows(db, scope, org_id, body.ids)
    changed = 0
    def apply():
        nonlocal changed
        for req in rows:
            try:
                changed += int(flow.bulk_stage(db, req, scope, body.stage, body.comment, body.on))
            except (flow.WorkflowError, assets.AssetRequestError, flow.asset_route.RouteError) as exc:
                raise flow.WorkflowError(f"Заявка № {req.number}: {exc}. Изменения не сохранены ни по одной заявке") from None
    _run(db, apply)
    db.commit()
    return {"changed":changed, "requests":_out(db, rows, scope)}


@router.post("/asset-requests/{request_id}/workflow/contract")
def set_contract(request_id: int, body: LegalContractIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.legal_contract(db, req, scope, body.contract_id))
    return _save(db, req, scope)


@router.post("/asset-requests/{request_id}/workflow/contracts", response_model=ContractOut, status_code=201)
def new_contract(request_id: int, body: NewContractIn, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    _run(db, lambda: flow.need(scope, req, "legal", "legal_review"))
    if not req.counterparty_id or not req.legal_entity_id:
        raise HTTPException(422, detail="CFO должен указать контрагента и юрлицо покупателя")
    if db.get(Currency, body.currency_id) is None:
        raise HTTPException(422, detail="Валюта не найдена")
    if req.periodic_id is not None or assets.linked_payments(db, req):
        raise HTTPException(422, detail="У заявки уже есть график или платежи. Привязать новый договор нельзя")
    # Юрист создаёт договор только для финансового решения этой заявки.
    contract = Contract(organization_id=req.organization_id, counterparty_id=req.counterparty_id,
        legal_entity_id=req.legal_entity_id, kind="leasing" if req.purchase_kind == "leasing" else "supplier",
        project_id=req.project_id if req.cost_kind == "invest" else None, **body.model_dump())
    db.add(contract)
    try:
        db.flush()
        _run(db, lambda: flow.legal_contract(db, req, scope, contract.id))
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, detail="Такой договор уже есть") from None
    return contract


@router.post("/asset-requests/{request_id}/workflow/suppliers", response_model=CounterpartyOut, status_code=201)
def new_supplier(request_id: int, body: CounterpartyCreate, user: CurrentUser, db: DbSession):
    req, scope = locked(db, user, request_id)
    who = "buyer" if req.workflow_stage == "selection" else "cfo"
    _run(db, lambda: flow.need(scope, req, who, "selection" if who == "buyer" else "financing"))
    # Встроенная форма не принимает банковские реквизиты или чужие ссылки.
    if body.bank_id is not None or body.account_number is not None:
        raise HTTPException(422, detail="Банковские реквизиты заполняются в справочнике контрагентов")
    supplier = Counterparty(organization_id=req.organization_id, **{**body.model_dump(), "is_supplier": True})
    db.add(supplier)
    try:
        db.flush()
        assets.event(db, req, user, "supplier", f"Добавлен поставщик: {supplier.name}")
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, detail="Контрагент с таким ИНН уже есть; выберите его из списка") from None
    return supplier


@router.post("/asset-requests/{request_id}/workflow/files", status_code=201)
async def upload(request_id: int, filename: Annotated[str, Query(min_length=1, max_length=255)],
                 kind: Literal["offer", "contract", "other", "supply"], request: Request, user: CurrentUser, db: DbSession,
                 offer_id: int | None = None):
    req, scope = locked(db, user, request_id)
    if not flow.document_right(scope, req, kind):
        raise HTTPException(403, detail="Нет права прикладывать файлы на этом этапе")
    if kind == "offer":
        item = _run(db, lambda: flow.offer(db, req, offer_id))
        if item.rejected:
            raise HTTPException(422, detail="Нельзя дополнять отклонённый вариант")
    elif offer_id is not None:
        raise HTTPException(422, detail="Файл договора прикрепляется к заявке, без варианта КП")
    filename = PurePosixPath(filename.replace("\\", "/")).name
    content_type = FILE_TYPES.get(PurePosixPath(filename).suffix.lower())
    if not content_type:
        raise HTTPException(422, detail="Разрешены PDF, Word, Excel и изображения")
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > MAX_FILE_BYTES:
            raise HTTPException(413, detail="Файл больше 10 МБ")
        chunks.append(chunk)
    if not size:
        raise HTTPException(422, detail="Файл пуст")
    file = AssetRequestDocument(request_id=req.id, offer_id=offer_id, kind=kind, filename=filename,
          content_type=content_type, data=b"".join(chunks), size=size, uploaded_by=user.id)
    db.add(file)
    db.flush()
    assets.event(db, req, user, "file", f"{filename}" + (f"; вариант № {offer_id}" if offer_id else
        "; документ поставщика" if kind == "supply" else "; договор"))
    file_id = file.id
    db.commit()
    return {"id": file_id, "filename": filename}


@router.get("/asset-request-documents/{file_id}")
def download(file_id: int, user: CurrentUser, db: DbSession):
    file = db.get(AssetRequestDocument, file_id)
    if file is None:
        raise HTTPException(404, detail="Файл не найден")
    _request(db, user, file.request_id)
    return Response(file.data, media_type=file.content_type,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.filename)}"})
