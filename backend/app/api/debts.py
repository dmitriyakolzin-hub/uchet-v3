"""Графики кредитов, займов и лизинга (docs/TZ.md, раздел 36, «Детали 28.1»). Смотрят все с правом просмотра
(кроме руководителей ЦФО и ЦФУ), заводят, правят и закладывают в план — финансовый директор и администратор."""

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.access import forbid_scoped, get_organization_for
from app.api.budgets import _get_version
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import Budget, BudgetVersion, DebtSchedule, Operation, User
from app.services import debt_calendar, debt_finder, debts
from app.services.debt_calendar import DebtCalendarError
from app.services.debts import DebtError
from app.services.excel_import import XLSX_TYPE

router = APIRouter(prefix="/api", tags=["Кредиты и лизинг"])

MAX_FILE_BYTES = 10 * 1024 * 1024
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
Amount = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]


def _organization(db: Session, user: User, organization_id: int, perm: Perm) -> None:
    get_organization_for(db, user, organization_id, perm)
    forbid_scoped(db, user, organization_id)


def _schedule(db: Session, user: User, schedule_id: int, perm: Perm) -> DebtSchedule:
    s = db.get(DebtSchedule, schedule_id)
    if s is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="График не найден")
    try:
        _organization(db, user, s.organization_id, perm)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="График не найден") from None
        raise
    return s


def _unprocessable(exc: Exception) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


class ScheduleIn(BaseModel):
    kind: Literal["loan", "leasing"]
    name: Name
    legal_entity_id: int
    counterparty_id: int | None = None
    contract_id: int | None = None
    cfo_id: int | None = None
    draw_article_id: int | None = None
    principal_article_id: int | None = None
    interest_article_id: int | None = None
    pl_article_id: int | None = None
    vat_rate: Annotated[Decimal, Field(ge=0, lt=100, max_digits=5, decimal_places=2)] | None = None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=1000)] = ""
    is_active: bool = True


class LineModel(BaseModel):
    pay_date: dt.date
    draw: Amount = Decimal("0")
    principal: Amount = Decimal("0")
    interest: Amount = Decimal("0")


class LineOut(LineModel):
    balance: Decimal  # остаток основного долга после строки


class VersionRef(BaseModel):
    id: int
    budget_title: str
    name: str
    status: str


class CalendarTermOut(BaseModel):
    id: int
    part: str
    name: str
    amount: Decimal
    day: int
    valid_from: dt.date
    valid_to: dt.date | None
    bank_account_id: int | None
    article_id: int | None


class CalendarDefaults(BaseModel):
    first_date: dt.date | None
    day: int | None
    amounts: dict[str, Decimal]


class ScheduleOut(ScheduleIn):
    id: int
    in_budget: bool
    calendar: list[CalendarTermOut]
    calendar_defaults: CalendarDefaults
    organization_id: int
    lines_count: int
    first_date: dt.date | None
    last_date: dt.date | None
    total_draw: Decimal
    total_principal: Decimal
    total_interest: Decimal
    debt_today: Decimal
    versions: list[VersionRef]


class ScheduleDetail(ScheduleOut):
    lines: list[LineOut]


def _version_refs(db: Session, s: DebtSchedule) -> list[VersionRef]:
    result = []
    for v in debts.laid_versions(db, s.id):
        budget = db.get(Budget, v.budget_id)
        result.append(VersionRef(id=v.id, budget_title=budget.title, name=v.name, status=v.status))
    return sorted(result, key=lambda r: (r.budget_title, r.id))


def _out(db: Session, s: DebtSchedule, detail: bool = False) -> ScheduleOut:
    zero = Decimal("0.00")
    data = dict(
        id=s.id, organization_id=s.organization_id, kind=s.kind, name=s.name, legal_entity_id=s.legal_entity_id,
        counterparty_id=s.counterparty_id, contract_id=s.contract_id, cfo_id=s.cfo_id,
        draw_article_id=s.draw_article_id, principal_article_id=s.principal_article_id,
        interest_article_id=s.interest_article_id, pl_article_id=s.pl_article_id, vat_rate=s.vat_rate, note=s.note,
        is_active=s.is_active, lines_count=len(s.lines),
        first_date=s.lines[0].pay_date if s.lines else None, last_date=s.lines[-1].pay_date if s.lines else None,
        total_draw=sum((ln.draw for ln in s.lines), zero), total_principal=sum((ln.principal for ln in s.lines), zero),
        total_interest=sum((ln.interest for ln in s.lines), zero), debt_today=debts.debt_at(s, dt.date.today()),
        versions=_version_refs(db, s), in_budget=s.in_budget,
        calendar=[CalendarTermOut(id=t.id, part=t.debt_part or "", name=t.name, amount=t.amount, day=t.day,
                                  valid_from=t.valid_from, valid_to=t.valid_to, bank_account_id=t.bank_account_id,
                                  article_id=t.article_id) for t in debt_calendar.terms_of(db, s.id)],
        calendar_defaults=CalendarDefaults(**vars(debt_calendar.defaults(s))),
    )
    if not detail:
        return ScheduleOut(**data)
    lines = [LineOut(pay_date=ln.pay_date, draw=ln.draw, principal=ln.principal, interest=ln.interest, balance=b)
             for ln, b in zip(s.lines, debts.balances(s))]
    return ScheduleDetail(**data, lines=lines)


def _apply(s: DebtSchedule, body: ScheduleIn) -> None:
    for name, value in body.model_dump().items():
        setattr(s, name, value)


@router.get("/organizations/{organization_id}/debt-schedules", response_model=list[ScheduleOut])
def list_schedules(organization_id: int, user: CurrentUser, db: DbSession):
    _organization(db, user, organization_id, Perm.VIEW)
    items = db.scalars(select(DebtSchedule).where(DebtSchedule.organization_id == organization_id)
                       .order_by(DebtSchedule.is_active.desc(), DebtSchedule.kind, DebtSchedule.name))
    return [_out(db, s) for s in items]


@router.post("/organizations/{organization_id}/debt-schedules", response_model=ScheduleDetail,
             status_code=status.HTTP_201_CREATED)
def create_schedule(organization_id: int, body: ScheduleIn, user: CurrentUser, db: DbSession):
    _organization(db, user, organization_id, Perm.SUPERVISE)
    s = DebtSchedule(organization_id=organization_id)
    _apply(s, body)
    try:
        debts.validate(db, s)
    except DebtError as exc:
        raise _unprocessable(exc) from None
    db.add(s)
    db.commit()
    return _out(db, s, detail=True)


@router.get("/debt-schedules/template.xlsx")
def schedule_template(user: CurrentUser):
    return Response(debts.template_xlsx(), media_type=XLSX_TYPE,
                    headers={"Content-Disposition": 'attachment; filename="debt_schedule.xlsx"'})


@router.get("/debt-schedules/{schedule_id}", response_model=ScheduleDetail)
def get_schedule(schedule_id: int, user: CurrentUser, db: DbSession):
    return _out(db, _schedule(db, user, schedule_id, Perm.VIEW), detail=True)


def _refreshed(db: Session, s: DebtSchedule, user: User) -> None:
    """График изменился: черновики бюджетов и срок платежей календаря пересчитываются («Детали 33.2», «4 а»)."""
    try:
        debts.refresh(db, s, user)
        debt_calendar.refresh(db, s)
    except (DebtError, DebtCalendarError) as exc:
        db.rollback()
        raise _unprocessable(exc) from None


@router.put("/debt-schedules/{schedule_id}", response_model=ScheduleDetail)
def update_schedule(schedule_id: int, body: ScheduleIn, user: CurrentUser, db: DbSession):
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    _apply(s, body)
    try:
        debts.validate(db, s)
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.flush()
    _refreshed(db, s, user)
    db.commit()
    return _out(db, s, detail=True)


@router.delete("/debt-schedules/{schedule_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_schedule(schedule_id: int, user: CurrentUser, db: DbSession):
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    try:
        debts.check_delete(db, s)
    except DebtError as exc:
        raise _unprocessable(exc) from None
    debt_calendar.remove(db, s)  # неутверждённые заявки календаря не нужны; согласованные и оплаченные остаются
    db.delete(s)
    db.commit()


@router.put("/debt-schedules/{schedule_id}/lines", response_model=ScheduleDetail)
def put_lines(schedule_id: int, body: list[LineModel], user: CurrentUser, db: DbSession):
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    try:
        debts.set_lines(db, s, [debts.LineIn(**ln.model_dump()) for ln in body])
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    _refreshed(db, s, user)
    db.commit()
    return _out(db, s, detail=True)


# --- Платёжный календарь и бюджеты (docs/TZ.md, раздел 36, «Детали 33.2») ---


class CalendarIn(BaseModel):
    first_date: dt.date
    day: int = Field(ge=1, le=31)
    amounts: dict[Literal["principal", "interest", "payment"], Amount]
    bank_account_id: int | None = None
    cfo_id: int | None = None
    executor_id: int | None = None


@router.post("/debt-schedules/{schedule_id}/calendar", response_model=ScheduleDetail)
def put_to_calendar(schedule_id: int, body: CalendarIn, user: CurrentUser, db: DbSession):
    """Перенести график в периодические платежи (повтор заменяет прежние условия графика)."""
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    try:
        debt_calendar.to_calendar(db, s, body.first_date, body.day, body.amounts, body.bank_account_id,
                                  body.cfo_id, body.executor_id, user)
    except DebtCalendarError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.commit()
    return _out(db, s, detail=True)


@router.delete("/debt-schedules/{schedule_id}/calendar", response_model=ScheduleDetail)
def remove_from_calendar(schedule_id: int, user: CurrentUser, db: DbSession):
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    debt_calendar.remove(db, s)
    db.commit()
    return _out(db, s, detail=True)


class InBudgetIn(BaseModel):
    in_budget: bool


class InBudgetOut(BaseModel):
    schedule: ScheduleDetail
    versions: int  # в скольких черновиках лежит график


@router.post("/debt-schedules/{schedule_id}/in-budget", response_model=InBudgetOut)
def set_in_budget(schedule_id: int, body: InBudgetIn, user: CurrentUser, db: DbSession):
    """«Учитывать в бюджетах»: график сам закладывается во все черновики версий; снятие — убирает из черновиков."""
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    s.in_budget = body.in_budget
    try:
        count = debts.sync_budgets(db, s, user)
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.commit()
    return InBudgetOut(schedule=_out(db, s, detail=True), versions=count)


class UploadOut(BaseModel):
    schedule: ScheduleDetail
    loaded: int
    skipped: list[str]


@router.post("/debt-schedules/{schedule_id}/lines.xlsx", response_model=UploadOut)
async def upload_lines(schedule_id: int, request: Request, user: CurrentUser, db: DbSession):
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    raw = await request.body()
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Файл пуст")
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, detail="Файл больше 10 МБ")
    try:
        parsed = await run_in_threadpool(debts.parse_xlsx, raw)
        loaded = debts.set_lines(db, s, parsed.lines)
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    _refreshed(db, s, user)
    db.commit()
    return UploadOut(schedule=_out(db, s, detail=True), loaded=loaded, skipped=parsed.skipped)


@router.get("/debt-schedules/{schedule_id}/lines.xlsx")
def download_lines(schedule_id: int, user: CurrentUser, db: DbSession):
    s = _schedule(db, user, schedule_id, Perm.VIEW)
    return Response(debts.template_xlsx(s), media_type=XLSX_TYPE,
                    headers={"Content-Disposition": f'attachment; filename="debt_schedule_{s.id}.xlsx"'})


# --- Кредиты и лизинг из журнала (docs/TZ.md, раздел 36, «Детали 28.10») ---


class CandidateOut(BaseModel):
    key: str
    kind: str
    name: str
    legal_entity_id: int
    counterparty_id: int | None
    contract_id: int | None
    first_date: dt.date | None
    last_date: dt.date | None
    total_draw: Decimal
    total_principal: Decimal
    total_interest: Decimal
    balance: Decimal | None  # кредит: долг по журналу на сегодня
    regular: Decimal | None
    note: str
    facts: int
    forecast: int
    existing_id: int | None  # график на эту группу уже заведён


class FromJournalIn(BaseModel):
    keys: list[str] = Field(min_length=1, max_length=200)
    horizon: dt.date | None = None  # прогноз по этот день; пусто — до конца следующего года


def _horizon(value: dt.date | None) -> dt.date:
    return value or dt.date(dt.date.today().year + 1, 12, 31)


@router.get("/organizations/{organization_id}/debt-schedules/candidates", response_model=list[CandidateOut])
def debt_candidates(organization_id: int, user: CurrentUser, db: DbSession, horizon: dt.date | None = None):
    """Кредиты и лизинг, найденные в журнале: факт и прогноз для будущего графика."""
    _organization(db, user, organization_id, Perm.VIEW)
    today, until = dt.date.today(), _horizon(horizon)
    existing = list(db.scalars(select(DebtSchedule).where(DebtSchedule.organization_id == organization_id)))
    result = []
    zero = Decimal("0.00")
    for g in debt_finder.find(db, organization_id):
        facts = debt_finder.fact_lines(g, today)
        plan = debt_finder.forecast(g, today, until)
        result.append(CandidateOut(
            key=g.key, kind=g.kind, name=debt_finder.title(db, g), legal_entity_id=g.legal_entity_id,
            counterparty_id=g.counterparty_id, contract_id=g.contract_id,
            first_date=facts[0].pay_date if facts else None, last_date=facts[-1].pay_date if facts else None,
            total_draw=sum((f.draw for f in facts), zero), total_principal=sum((f.principal for f in facts), zero),
            total_interest=sum((f.interest for f in facts), zero),
            balance=g.balance if g.kind == "loan" else None, regular=plan.regular, note=plan.note,
            facts=len(facts), forecast=len(plan.lines),
            existing_id=next((s.id for s in existing if debt_finder.matches(s, g)), None)))
    return result


@router.post("/organizations/{organization_id}/debt-schedules/from-journal", response_model=list[ScheduleOut],
             status_code=status.HTTP_201_CREATED)
def schedules_from_journal(organization_id: int, body: FromJournalIn, user: CurrentUser, db: DbSession):
    """Завести графики по найденным группам: строки — факт из журнала и прогноз; статьи подбираются по факту."""
    _organization(db, user, organization_id, Perm.SUPERVISE)
    today, until = dt.date.today(), _horizon(body.horizon)
    groups = {g.key: g for g in debt_finder.find(db, organization_id)}
    existing = list(db.scalars(select(DebtSchedule).where(DebtSchedule.organization_id == organization_id)))
    created = []
    try:
        for key in dict.fromkeys(body.keys):
            g = groups.get(key)
            if g is None:
                raise DebtError("Группа не найдена в журнале — обновите список")
            if any(debt_finder.matches(s, g) for s in existing):
                raise DebtError(f"«{debt_finder.title(db, g)}»: график уже заведён — обновите в нём факт")
            s = DebtSchedule(organization_id=organization_id, kind=g.kind, name=debt_finder.title(db, g),
                             legal_entity_id=g.legal_entity_id, counterparty_id=g.counterparty_id,
                             contract_id=g.contract_id, vat_rate=Decimal("20") if g.kind == "leasing" else None,
                             note="Заведён по журналу", is_active=True, **debt_finder.guess_articles(db, g))
            debts.validate(db, s)
            db.add(s)
            db.flush()
            debts.set_lines(db, s, debt_finder.fact_lines(g, today) + debt_finder.forecast(g, today, until).lines)
            created.append(s)
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.commit()
    return [_out(db, s) for s in created]


@router.post("/debt-schedules/{schedule_id}/refresh-facts", response_model=ScheduleDetail)
def refresh_facts(schedule_id: int, user: CurrentUser, db: DbSession):
    """Строки по сегодня включительно — факт из журнала; строки после сегодня остаются как были."""
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    g = debt_finder.group_of(db, s)
    try:
        debts.set_lines(db, s, debt_finder.refresh_lines(s, g, dt.date.today()))
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    _refreshed(db, s, user)
    db.commit()
    return _out(db, s, detail=True)


# --- План версии бюджета ---


class LayIn(BaseModel):
    schedule_ids: list[int] | None = Field(default=None, max_length=200)  # None — все действующие графики


class LayOut(BaseModel):
    schedules: int
    cells: int


class LaidOut(BaseModel):
    schedule_ids: list[int]


def _version_schedules(db: Session, user: User, version_id: int, perm: Perm) -> tuple[BudgetVersion, int]:
    version = _get_version(db, user, version_id, perm)
    organization_id = db.get(Budget, version.budget_id).organization_id
    forbid_scoped(db, user, organization_id)
    return version, organization_id


@router.get("/budget-versions/{version_id}/debt-plan", response_model=LaidOut)
def laid_schedules(version_id: int, user: CurrentUser, db: DbSession):
    version, _ = _version_schedules(db, user, version_id, Perm.VIEW)
    ids = db.scalars(select(Operation.plan_debt_id).where(Operation.budget_version_id == version.id,
                                                          Operation.plan_debt_id.is_not(None)).distinct())
    return LaidOut(schedule_ids=sorted(ids))


@router.post("/budget-versions/{version_id}/debt-plan", response_model=LayOut)
def lay_schedules(version_id: int, body: LayIn, user: CurrentUser, db: DbSession):
    version, organization_id = _version_schedules(db, user, version_id, Perm.SUPERVISE)
    query = select(DebtSchedule).where(DebtSchedule.organization_id == organization_id)
    if body.schedule_ids is None:
        query = query.where(DebtSchedule.is_active)
    else:
        query = query.where(DebtSchedule.id.in_(body.schedule_ids))
    schedules = list(db.scalars(query.order_by(DebtSchedule.id)))
    if body.schedule_ids is not None and len(schedules) != len(set(body.schedule_ids)):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="График не найден")
    cells = 0
    try:
        for s in schedules:
            cells += debts.lay(db, version, s, user)
    except DebtError as exc:
        db.rollback()
        raise _unprocessable(exc) from None
    db.commit()
    return LayOut(schedules=len(schedules), cells=cells)


@router.delete("/budget-versions/{version_id}/debt-plan", response_model=LayOut)
def unlay_schedule(version_id: int, schedule_id: int, user: CurrentUser, db: DbSession):
    version, _ = _version_schedules(db, user, version_id, Perm.SUPERVISE)
    s = _schedule(db, user, schedule_id, Perm.SUPERVISE)
    if version.status != "draft":
        raise _unprocessable(DebtError("Убрать график можно только из черновика версии"))
    cells = debts.unlay(db, version, s)
    db.commit()
    return LayOut(schedules=1, cells=cells)
