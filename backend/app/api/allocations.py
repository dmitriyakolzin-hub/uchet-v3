"""Распределения в закрытии периода (docs/TZ.md, раздел 35, «Детали 27.3»): страховые по ФОТ, эквайринг по выручке,
фонд отпускных — процентом от ФОТ. Правила и выполнение — у тех, кто закрывает период (право «проведение»)."""

from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.access import forbid_scoped, get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import Account, AllocationRule, AllocationRun, Cfo, Counterparty, LegalEntity, Operation, User
from app.services import allocations
from app.services.allocations import AllocationError

router = APIRouter(prefix="/api", tags=["Распределения"])

Year = Annotated[int, Field(ge=2000, le=2100)]
Month = Annotated[int, Field(ge=1, le=12)]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Money = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=2)]


def _organization(db: Session, user: User, organization_id: int) -> None:
    get_organization_for(db, user, organization_id, Perm.POST)
    forbid_scoped(db, user, organization_id)


def _rule(db: Session, user: User, rule_id: int) -> AllocationRule:
    rule = db.get(AllocationRule, rule_id)
    if rule is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Правило не найдено")
    _organization(db, user, rule.organization_id)
    return rule


def _unprocessable(exc: Exception) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


# --- Правила ---


class RuleIn(BaseModel):
    name: Name
    method: Literal["share", "percent"]
    percent: Annotated[Decimal, Field(gt=0, le=1000, max_digits=9, decimal_places=4)] | None = None
    base_article_ids: list[int] = Field(min_length=1, max_length=20)
    article_id: int
    debit_account_id: int | None = None  # пусто — счёт строки базы (20/26/44 у ФОТ)
    credit_account_id: int
    credit_counterparty_id: int | None = None
    is_active: bool = True


class RuleOut(RuleIn):
    id: int


def _out(rule: AllocationRule) -> RuleOut:
    return RuleOut(id=rule.id, name=rule.name, method=rule.method, percent=rule.percent,
                   base_article_ids=rule.base_article_ids, article_id=rule.article_id,
                   debit_account_id=rule.debit_account_id, credit_account_id=rule.credit_account_id,
                   credit_counterparty_id=rule.credit_counterparty_id, is_active=rule.is_active)


def _fill(db: Session, rule: AllocationRule, body: RuleIn) -> None:
    for name, value in body.model_dump().items():
        setattr(rule, name, value)
    if rule.method == "share":
        rule.percent = None
    if rule.credit_counterparty_id is not None:
        cp = db.get(Counterparty, rule.credit_counterparty_id)
        if cp is None or cp.organization_id != rule.organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Контрагент не найден")
    try:
        allocations.validate(db, rule)
    except AllocationError as exc:
        raise _unprocessable(exc) from None


@router.get("/organizations/{organization_id}/allocation-rules", response_model=list[RuleOut])
def list_rules(organization_id: int, user: CurrentUser, db: DbSession):
    _organization(db, user, organization_id)
    rules = db.scalars(select(AllocationRule).where(AllocationRule.organization_id == organization_id)
                       .order_by(AllocationRule.id))
    return [_out(r) for r in rules]


@router.post("/organizations/{organization_id}/allocation-rules", response_model=RuleOut, status_code=201)
def create_rule(organization_id: int, body: RuleIn, user: CurrentUser, db: DbSession):
    _organization(db, user, organization_id)
    rule = AllocationRule(organization_id=organization_id)
    _fill(db, rule, body)
    db.add(rule)
    db.commit()
    return _out(rule)


@router.put("/allocation-rules/{rule_id}", response_model=RuleOut)
def update_rule(rule_id: int, body: RuleIn, user: CurrentUser, db: DbSession):
    rule = _rule(db, user, rule_id)
    _fill(db, rule, body)
    db.commit()
    return _out(rule)


@router.delete("/allocation-rules/{rule_id}", status_code=204)
def delete_rule(rule_id: int, user: CurrentUser, db: DbSession):
    """Удалить можно правило без выполнений; иначе — в архив (is_active = false через PUT)."""
    rule = _rule(db, user, rule_id)
    if db.scalar(select(AllocationRun.id).where(AllocationRun.rule_id == rule.id).limit(1)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="По правилу уже есть распределения — отправьте его в архив или сначала отмените их")
    db.delete(rule)
    db.commit()


# --- Распределение за месяц ---


class PartOut(BaseModel):
    cfo_id: int | None
    cfo_name: str
    account_code: str
    base: Decimal
    amount: Decimal


class EntityRow(BaseModel):
    rule_id: int
    legal_entity_id: int
    legal_entity_name: str
    base: Decimal
    expected: Decimal | None  # percent — сумма по правилу
    done: Decimal | None  # уже распределено
    operation_ids: list[int]
    operation_numbers: list[int]


@router.get("/organizations/{organization_id}/allocations", response_model=list[EntityRow])
def month_state(organization_id: int, year: Year, month: Month, user: CurrentUser, db: DbSession):
    """По каждому действующему правилу и юрлицу: база месяца, сумма по правилу, что уже распределено."""
    _organization(db, user, organization_id)
    rules = db.scalars(select(AllocationRule).where(AllocationRule.organization_id == organization_id,
                                                    AllocationRule.is_active.is_(True)).order_by(AllocationRule.id))
    entities = list(db.scalars(select(LegalEntity).where(LegalEntity.organization_id == organization_id)
                               .order_by(LegalEntity.short_name)))
    rows = []
    for rule in rules:
        for entity in entities:
            parts = allocations.preview(db, rule, entity.id, year, month)
            runs = allocations.runs(db, rule.id, entity.id, year, month)
            if not parts and not runs:
                continue
            ops = [db.get(Operation, r.operation_id) for r in runs]
            rows.append(EntityRow(
                rule_id=rule.id, legal_entity_id=entity.id, legal_entity_name=entity.short_name,
                base=sum((p.base for p in parts), Decimal("0")),
                expected=sum((p.amount for p in parts), Decimal("0")) if rule.method == "percent" else None,
                done=sum((r.amount for r in runs), Decimal("0")) if runs else None,
                operation_ids=[o.id for o in ops if o], operation_numbers=[o.number for o in ops if o]))
    return rows


class RunIn(BaseModel):
    rule_id: int
    legal_entity_id: int
    year: Year
    month: Month
    total: Money | None = None  # share — сумма, которую раскладываем


def _entity(db: Session, rule: AllocationRule, legal_entity_id: int) -> None:
    entity = db.get(LegalEntity, legal_entity_id)
    if entity is None or entity.organization_id != rule.organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Юрлицо не найдено")


@router.post("/allocations/preview", response_model=list[PartOut])
def preview(body: RunIn, user: CurrentUser, db: DbSession):
    rule = _rule(db, user, body.rule_id)
    _entity(db, rule, body.legal_entity_id)
    try:
        parts = allocations.preview(db, rule, body.legal_entity_id, body.year, body.month, body.total)
    except AllocationError as exc:
        raise _unprocessable(exc) from None
    names = {c.id: (f"{c.code} " if c.code else "") + c.name
             for c in db.scalars(select(Cfo).where(Cfo.organization_id == rule.organization_id))}
    codes = {a.id: a.code for a in db.scalars(select(Account))}
    return [PartOut(cfo_id=p.cfo_id, cfo_name=names.get(p.cfo_id, "— без ЦФО —"), account_code=codes[p.account_id],
                    base=p.base, amount=p.amount)
            for p in sorted(parts, key=lambda x: -x.base)]


class RunOut(BaseModel):
    operation_ids: list[int]
    operation_numbers: list[int]
    amount: Decimal


@router.post("/allocations", response_model=RunOut)
def run(body: RunIn, user: CurrentUser, db: DbSession):
    """Распределить за месяц (повтор заменяет прежнее распределение этого правила по юрлицу)."""
    rule = _rule(db, user, body.rule_id)
    _entity(db, rule, body.legal_entity_id)
    if not rule.is_active:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Правило в архиве")
    try:
        ops = allocations.execute(db, rule, body.legal_entity_id, body.year, body.month, user, body.total)
    except AllocationError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.commit()
    runs = allocations.runs(db, rule.id, body.legal_entity_id, body.year, body.month)
    return RunOut(operation_ids=[o.id for o in ops], operation_numbers=[o.number for o in ops],
                  amount=sum((r.amount for r in runs), Decimal("0")))


@router.delete("/allocations", status_code=204)
def undo(rule_id: int, legal_entity_id: int, year: Year, month: Month, user: CurrentUser, db: DbSession):
    rule = _rule(db, user, rule_id)
    _entity(db, rule, legal_entity_id)
    if not allocations.undo(db, rule, legal_entity_id, year, month):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Распределения за этот месяц нет")
    db.commit()
