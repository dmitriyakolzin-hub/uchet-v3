"""Аренда из журнала (docs/TZ.md, раздел 36, «Детали 28.11»): по начислениям аренды — регламентные операции
и периодические платежи. Смотреть и заводить — право проводить (как регламентные операции и периодические платежи)."""

import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.access import forbid_scoped, get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import ContractPayment, RoutineRule
from app.services import periodic, rent_finder

router = APIRouter(prefix="/api", tags=["Аренда из журнала"])


class RuleCandidateOut(BaseModel):
    key: str
    name: str
    legal_entity_id: int
    counterparty_id: int | None
    contract_id: int | None
    article_id: int
    last_month: str  # ГГГГ-ММ
    last_amount: Decimal
    months: int  # месяцев с начислением
    cfos: int
    postings: int
    day: int
    valid_from: dt.date
    existing_id: int | None
    existing_name: str | None


class PaymentCandidateOut(BaseModel):
    key: str
    name: str
    legal_entity_id: int
    counterparty_id: int | None
    contract_id: int | None
    accrued_last: Decimal
    paid_months: int
    amount: Decimal
    day: int
    bank_account_id: int | None
    article_id: int | None
    cfo_id: int | None
    valid_from: dt.date
    existing_id: int | None


class RentOut(BaseModel):
    rules: list[RuleCandidateOut]
    payments: list[PaymentCandidateOut]


class RentIn(BaseModel):
    rules: list[str] = Field(default_factory=list, max_length=500)
    payments: list[str] = Field(default_factory=list, max_length=500)
    post: bool = False  # регламентные операции проводить сразу


class RentResult(BaseModel):
    rules: int
    payments: int


def _organization(db, user, organization_id: int) -> None:
    get_organization_for(db, user, organization_id, Perm.POST)
    forbid_scoped(db, user, organization_id)


def _main_cfo(pc: rent_finder.PaymentCandidate) -> int | None:
    """ЦФО платежа — если начисления по одному ЦФО (иначе без ЦФО: платёж за несколько помещений)."""
    return next(iter(pc.cfos)) if len(pc.cfos) == 1 else None


def _candidates(db, organization_id: int) -> tuple[rent_finder.Found, RentOut]:
    found = rent_finder.find(db, organization_id)
    cps, contracts, arts = rent_finder.names(db, organization_id)
    rules = list(db.scalars(select(RoutineRule).where(RoutineRule.organization_id == organization_id,
                                                      RoutineRule.is_active)))
    terms = list(db.scalars(select(ContractPayment).where(ContractPayment.organization_id == organization_id)))
    rent = rent_finder.rent_articles(db, organization_id)
    today = dt.date.today()
    out_rules = []
    for c in found.rules:
        existing = rent_finder.rule_exists(rules, c)
        out_rules.append(RuleCandidateOut(
            key=c.key, name=rent_finder.rule_name(c, cps, contracts, arts), legal_entity_id=c.legal_entity_id,
            counterparty_id=c.counterparty_id, contract_id=c.contract_id, article_id=c.article_id,
            last_month=f"{c.last_month[0]}-{c.last_month[1]:02d}", last_amount=c.last_amount, months=len(c.months),
            cfos=len(c.cfos), postings=len(c.last_postings), day=c.day, valid_from=c.valid_from,
            existing_id=existing.id if existing else None, existing_name=existing.name if existing else None))
    out_payments = []
    for pc in found.payments:
        existing = rent_finder.payment_exists(terms, pc)
        name = f"Аренда · {cps.get(pc.counterparty_id, 'без арендодателя')}" + (
            f" · № {contracts.get(pc.contract_id, '')}" if pc.contract_id else "")
        out_payments.append(PaymentCandidateOut(
            key=pc.key, name=name[:255], legal_entity_id=pc.legal_entity_id, counterparty_id=pc.counterparty_id,
            contract_id=pc.contract_id, accrued_last=pc.accrued_last, paid_months=len(pc.paid), amount=pc.amount,
            day=pc.day, bank_account_id=pc.bank_accounts.most_common(1)[0][0] if pc.bank_accounts else None,
            article_id=rent_finder.payment_article(db, organization_id, pc, rent), cfo_id=_main_cfo(pc),
            valid_from=rent_finder.next_month(today), existing_id=existing.id if existing else None))
    return found, RentOut(rules=out_rules, payments=out_payments)


@router.get("/organizations/{organization_id}/rent-from-journal", response_model=RentOut)
def rent_candidates(organization_id: int, user: CurrentUser, db: DbSession):
    """Начисления аренды в журнале: что можно сделать регламентной операцией и периодическим платежом."""
    _organization(db, user, organization_id)
    return _candidates(db, organization_id)[1]


@router.post("/organizations/{organization_id}/rent-from-journal", response_model=RentResult, status_code=201)
def rent_create(organization_id: int, body: RentIn, user: CurrentUser, db: DbSession):
    """Завести отмеченное: регламентные операции (образец — последний месяц начисления) и периодические платежи
    (заявки появятся в платёжном календаре на текущий и два следующих месяца)."""
    _organization(db, user, organization_id)
    found, out = _candidates(db, organization_id)
    rules = {c.key: c for c in found.rules}
    rule_out = {r.key: r for r in out.rules}
    pay_out = {p.key: p for p in out.payments}
    made_rules = made_payments = 0
    for key in dict.fromkeys(body.rules):
        if key not in rules:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Начисление не найдено — обновите список")
        if rule_out[key].existing_id is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail=f"«{rule_out[key].name}»: регламентная операция уже есть")
        db.add(rent_finder.make_rule(organization_id, rules[key], rule_out[key].name, body.post))
        made_rules += 1
    for key in dict.fromkeys(body.payments):
        p = pay_out.get(key)
        if p is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Арендодатель не найден — обновите список")
        if p.existing_id is not None:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"«{p.name}»: периодический платёж уже есть")
        if p.amount <= 0:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"«{p.name}»: сумма платежа не найдена")
        db.add(ContractPayment(
            organization_id=organization_id, contract_id=p.contract_id, legal_entity_id=p.legal_entity_id,
            counterparty_id=p.counterparty_id, name=p.name, frequency="month", valid_from=p.valid_from, day=p.day,
            amount=p.amount, bank_account_id=p.bank_account_id, article_id=p.article_id, cfo_id=p.cfo_id,
            description="по начислениям аренды в журнале", created_by=user.id))
        made_payments += 1
    db.flush()
    if made_payments:
        periodic.ensure(db, organization_id)
    db.commit()
    return RentResult(rules=made_rules, payments=made_payments)
