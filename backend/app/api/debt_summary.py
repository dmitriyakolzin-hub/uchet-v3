"""Загрузка сводки кредитов и лизинга (docs/TZ.md, раздел 39, «Детали 31.1»): разбор файла, сопоставление оплат
с договорами, графики «факт + прогноз». Право — как у графиков (финансовый директор, администратор); проставить
договор в операциях — ещё и право проводить."""

import datetime as dt
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.access import get_organization_for
from app.api.debts import MAX_FILE_BYTES, _organization, _unprocessable
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import LegalEntity
from app.services import debt_summary
from app.services.debt_summary import SummaryError, SummaryRow
from app.services.debts import DebtError
from app.services.journal import JournalError

router = APIRouter(prefix="/api", tags=["Кредиты и лизинг"])


class RowModel(BaseModel):
    key: str
    kind: Literal["loan", "leasing"]
    sheet: str
    row: int
    party: str
    number: str
    contract_date: dt.date | None = None
    as_of: dt.date
    balance: Decimal
    end_date: dt.date | None = None
    payment: Decimal | None = None
    interest: Decimal | None = None
    total: Decimal | None = None


class ParseOut(BaseModel):
    rows: list[RowModel]
    warnings: list[str]


class MatchIn(BaseModel):
    legal_entity_id: int
    date_from: dt.date
    rows: list[RowModel] = Field(min_length=1, max_length=500)
    parties: dict[str, int | None] = {}  # ключ контрагента сводки → контрагент (null — завести нового)
    assignments: dict[int, str] = {}  # проводка → строка сводки ("" — не относится ни к одному договору)


class ApplyIn(MatchIn):
    selected: list[str] = Field(min_length=1)
    stamp: bool = True


class Candidate(BaseModel):
    id: int
    name: str
    score: float


class PartyOut(BaseModel):
    key: str
    name: str
    counterparty_id: int | None
    counterparty_name: str | None
    auto: bool
    candidates: list[Candidate]


class PaymentOut(BaseModel):
    posting_id: int
    operation_id: int
    op_number: int
    op_date: dt.date
    status: str
    amount: Decimal
    what: str
    description: str
    party_key: str
    row_key: str | None
    reason: str


class ForecastLine(BaseModel):
    pay_date: dt.date
    principal: Decimal
    interest: Decimal


class RowOut(RowModel):
    party_key: str
    contract_id: int | None
    payments: int
    paid: Decimal
    fact_by_month: dict[str, Decimal]
    remaining: Decimal
    regular: Decimal | None
    fact_regular: Decimal | None
    forecast: list[ForecastLine]
    rate_source: str
    warnings: list[str]


class MatchOut(BaseModel):
    parties: list[PartyOut]
    rows: list[RowOut]
    unmatched: list[PaymentOut]
    months: list[str]


class ApplyOut(BaseModel):
    counterparties: int
    contracts: int
    created: int
    updated: int
    stamped: int
    errors: list[str]


def _rows(body: MatchIn) -> list[SummaryRow]:
    return [SummaryRow(**r.model_dump()) for r in body.rows]


def _entity(db, organization_id: int, entity_id: int) -> None:
    le = db.get(LegalEntity, entity_id)
    if le is None or le.organization_id != organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Юрлицо не найдено")


@router.post("/organizations/{organization_id}/debt-summary/parse", response_model=ParseOut)
async def parse_summary(organization_id: int, request: Request, user: CurrentUser, db: DbSession):
    _organization(db, user, organization_id, Perm.SUPERVISE)
    raw = await request.body()
    if not raw:
        raise _unprocessable(SummaryError("Файл пустой"))
    if len(raw) > MAX_FILE_BYTES:
        raise _unprocessable(SummaryError("Файл больше 10 МБ"))
    try:
        rows, warnings = debt_summary.parse(raw)
    except SummaryError as exc:
        raise _unprocessable(exc) from None
    return ParseOut(rows=[RowModel(**r.__dict__) for r in rows], warnings=warnings)


@router.post("/organizations/{organization_id}/debt-summary/match", response_model=MatchOut)
def match_summary(organization_id: int, body: MatchIn, user: CurrentUser, db: DbSession):
    """Сопоставление без записи: контрагенты, оплаты по договорам, прогноз; нераспознанные оплаты — списком."""
    _organization(db, user, organization_id, Perm.SUPERVISE)
    _entity(db, organization_id, body.legal_entity_id)
    rows = _rows(body)
    today = dt.date.today()
    parties = debt_summary.resolve_parties(db, organization_id, rows, body.parties)
    contracts = debt_summary._contract_ids(db, organization_id, body.legal_entity_id, rows, parties)
    pays = debt_summary.payments(db, organization_id, body.legal_entity_id, body.date_from, rows, parties, contracts,
                                 body.assignments)
    party_of_cp = {p.counterparty_id: p.key for p in parties.values() if p.counterparty_id}
    out_rows = []
    for r in rows:
        mine = [p for p in pays if p.row_key == r.key]
        plan = debt_summary.build(r, mine, today)
        out_rows.append(RowOut(
            **RowModel(**r.__dict__).model_dump(), party_key=r.party_key, contract_id=contracts.get(r.key),
            payments=len(mine), paid=plan.paid, fact_by_month=plan.fact_by_month, remaining=plan.remaining,
            regular=plan.regular, fact_regular=plan.fact_regular, rate_source=plan.rate_source,
            warnings=plan.warnings,
            forecast=[ForecastLine(pay_date=ln.pay_date, principal=ln.principal, interest=ln.interest)
                      for ln in plan.forecast]))
    months = []
    day = dt.date(body.date_from.year, body.date_from.month, 1)
    while day <= today and len(months) < 36:
        months.append(f"{day:%Y-%m}")
        day = debt_summary._add_months(day, 1, 1)
    return MatchOut(
        parties=[PartyOut(key=p.key, name=p.name, counterparty_id=p.counterparty_id,
                          counterparty_name=p.counterparty_name, auto=p.auto,
                          candidates=[Candidate(id=i, name=n, score=s) for i, n, s in p.candidates])
                 for p in parties.values()],
        rows=out_rows,
        unmatched=[PaymentOut(**{k: getattr(p, k) for k in (
            "posting_id", "operation_id", "op_number", "op_date", "status", "amount", "what", "description",
            "row_key", "reason")}, party_key=party_of_cp.get(p.counterparty_id, ""))
            for p in pays if p.row_key is None],
        months=months)


@router.post("/organizations/{organization_id}/debt-summary/apply", response_model=ApplyOut)
def apply_summary(organization_id: int, body: ApplyIn, user: CurrentUser, db: DbSession):
    """Завести договоры и графики (существующий график договора обновляется), проставить договоры в оплатах."""
    _organization(db, user, organization_id, Perm.SUPERVISE)
    if body.stamp:
        get_organization_for(db, user, organization_id, Perm.POST)
    _entity(db, organization_id, body.legal_entity_id)
    try:
        result = debt_summary.apply(db, user, organization_id, body.legal_entity_id, body.date_from, _rows(body),
                                    body.parties, body.assignments, set(body.selected), body.stamp, dt.date.today())
    except (SummaryError, DebtError, JournalError) as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.commit()
    return ApplyOut(**result.__dict__)
