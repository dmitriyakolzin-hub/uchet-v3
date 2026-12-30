"""Договоры лизинга (docs/TZ.md, раздел 28, «Детали 21.2»): по каждому договору — имущество, заявки и платежи.

Смотреть — право на имущество и на просмотр учёта (финансовый директор, бухгалтер, финансовый менеджер, CEO);
руководителю ЦФО — недоступно.
"""

import datetime as dt
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.access import forbid_scoped, get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import AssetRequest, Contract, Counterparty, LegalEntity
from app.schemas.reference import ContractOut
from app.models.asset import ASSET_REQUEST_STATUSES, ASSET_STATUSES
from app.services import asset_lease_contracts as common, leasing
from app.services.assets import cfo_labels, contract_label
from app.services.payment_requests import STATUS_TITLES

router = APIRouter(prefix="/api", tags=["Имущество"])


class ContractLeaseIn(BaseModel):
    lease_monthly: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    lease_months: int = Field(ge=1, le=leasing.MAX_MONTHS)
    lease_first_on: dt.date
    lease_advance: Decimal = Field(default=Decimal(0), ge=0, max_digits=18, decimal_places=2)
    lease_advance_on: dt.date | None = None
    lease_buyout: Decimal = Field(default=Decimal(0), ge=0, max_digits=18, decimal_places=2)
    lease_buyout_on: dt.date | None = None
    confirmed_count: int = Field(default=0, ge=0)
    basis_prices: dict[int, Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]] = Field(default_factory=dict)


def _editable_contract(db, user, contract_id):
    c = db.get(Contract, contract_id)
    if not c or c.kind != "leasing":
        raise HTTPException(404, detail="Договор лизинга не найден")
    get_organization_for(db, user, c.organization_id, Perm.SUPERVISE)
    forbid_scoped(db, user, c.organization_id)
    return c


@router.get("/contracts/{contract_id}/asset-lease")
def read_conditions(contract_id: int, user: CurrentUser, db: DbSession):
    c = _editable_contract(db, user, contract_id)
    terms = leasing.lease_terms(db, c.id)
    members = list(db.scalars(select(AssetRequest).where(AssetRequest.organization_id == c.organization_id,
        AssetRequest.periodic_id == terms.id).order_by(AssetRequest.number))) if terms else []
    return {"contract": ContractOut.model_validate(c), "members": [r.number for r in members],
            "basis": [{"id": r.id, "number": r.number, "name": r.model_name or r.name, "quantity": r.quantity,
                       "price": str(r.lease_basis_price) if r.lease_basis_price else None} for r in members if not r.price],
            "monthly": str(terms.amount) if terms else None, "months": leasing.months_of(terms) if terms else None,
            "first_on": terms.valid_from if terms else None}


@router.put("/contracts/{contract_id}/asset-lease", response_model=ContractOut)
def set_conditions(contract_id: int, body: ContractLeaseIn, user: CurrentUser, db: DbSession):
    c = _editable_contract(db, user, contract_id)
    db.refresh(c, with_for_update=True)
    data = body.model_dump(exclude={"confirmed_count", "basis_prices"})
    for part, title in common.PARTS.items():
        key = "lease_" + part
        if data[key] and not data[key + "_on"]:
            raise HTTPException(422, detail=f"{title}. Укажите дату оплаты")
        if not data[key]:
            data[key + "_on"] = None
    if body.lease_advance and body.lease_buyout and body.lease_buyout_on < body.lease_advance_on:
        raise HTTPException(422, detail="Дата выкупа раньше даты первоначального взноса")
    try:
        common.configure(db, c, user, data, body.confirmed_count, body.basis_prices)
        db.commit()
    except leasing.LeasingError as exc:
        db.rollback()
        raise HTTPException(422, detail=str(exc)) from None
    return c


class LeaseItemOut(BaseModel):
    quantity: int
    id: int
    number: str
    name: str
    cfo_name: str
    status_title: str
    upgraded_price: Decimal | None
    request_number: int | None


class LeaseRequestOut(BaseModel):
    share: Decimal | None
    price: Decimal | None
    id: int
    number: int
    name: str
    quantity: int
    lease_payment: Decimal | None
    status_title: str


class LeasePaymentOut(BaseModel):
    part: str | None
    number: int
    pay_date: dt.date
    amount: Decimal
    status: str
    status_title: str


class LeaseContractOut(BaseModel):
    shared: bool
    advance: Decimal | None
    advance_on: dt.date | None
    buyout: Decimal | None
    buyout_on: dt.date | None
    is_active: bool
    id: int
    title: str
    legal_entity_id: int
    counterparty_id: int
    counterparty_name: str
    legal_entity_name: str
    payment: Decimal | None  # в месяц
    months: int | None
    start: dt.date | None
    end: dt.date | None
    total: Decimal | None  # платёж × срок
    paid: Decimal
    remaining: Decimal | None
    requests: list[LeaseRequestOut]
    items: list[LeaseItemOut]
    payments: list[LeasePaymentOut]


@router.get("/organizations/{organization_id}/leasing", response_model=list[LeaseContractOut])
def leasing_contracts(organization_id: int, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.ASSETS)
    get_organization_for(db, user, organization_id, Perm.VIEW)
    forbid_scoped(db, user, organization_id)
    views = leasing.overview(db, organization_id)
    cfos = cfo_labels(db, organization_id)
    counterparties = dict(db.execute(select(Counterparty.id, Counterparty.name)
                                     .where(Counterparty.organization_id == organization_id)).all())
    entities = dict(db.execute(select(LegalEntity.id, LegalEntity.short_name)
                               .where(LegalEntity.organization_id == organization_id)).all())
    result = []
    for v in views:
        by_receipt = {}
        for r in v.requests:
            for item in leasing.request_items(db, r):
                by_receipt[item.id] = r.number
        result.append(LeaseContractOut(
            shared=v.contract.lease_monthly is not None, is_active=v.contract.is_active,
            advance=v.contract.lease_advance, advance_on=v.contract.lease_advance_on,
            buyout=v.contract.lease_buyout, buyout_on=v.contract.lease_buyout_on,
            id=v.contract.id, title=contract_label(v.contract), legal_entity_id=v.contract.legal_entity_id,
            counterparty_id=v.contract.counterparty_id,
            counterparty_name=counterparties.get(v.contract.counterparty_id, ""),
            legal_entity_name=entities.get(v.contract.legal_entity_id, ""),
            payment=v.terms.amount if v.terms else v.contract.lease_monthly, months=v.months,
            start=v.terms.valid_from if v.terms else v.contract.lease_first_on,
            end=v.terms.valid_to if v.terms else (common.end_date(v.contract) if v.contract.lease_monthly else None),
            total=v.total, paid=v.paid, remaining=(v.total - v.paid) if v.total is not None else None,
            requests=[LeaseRequestOut(id=r.id, number=r.number, name=r.model_name or r.name, quantity=r.quantity,
                                      lease_payment=r.lease_payment, share=r.lease_total_share, price=common.basis(r),
                                      status_title=ASSET_REQUEST_STATUSES[r.status])
                      for r in v.requests],
            items=[LeaseItemOut(id=i.id, number=i.number, name=i.name, quantity=i.quantity, cfo_name=cfos.get(i.cfo_id, ""),
                                status_title=ASSET_STATUSES[i.status], upgraded_price=i.upgraded_price,
                                request_number=by_receipt.get(i.id)) for i in v.items],
            payments=[LeasePaymentOut(number=p.number, part=p.lease_part, pay_date=p.pay_date, amount=p.amount, status=p.status,
                                      status_title=STATUS_TITLES[p.status]) for p in v.payments]))
    return result
