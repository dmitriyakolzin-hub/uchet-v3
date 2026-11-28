"""Штатное расписание (docs/TZ.md, раздел 33, «Детали 25.2»).

Смотрят все с просмотром организации; руководитель ЦФО — свою ветку, руководитель ЦФУ — свой ЦФУ (видят ФИО
и оклады — решение владельца 3 а). Меняют финансовый директор и администратор (право SUPERVISE, решение 4 б)."""

import datetime as dt
from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.access import (branch_ids, cfo_scope, executor_scope, get_organization_for, get_organization_viewer,
                            org_permissions)
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import Cfo, Employee, Executor, StaffPosition, StaffPositionTerm, User
from app.services import staff as service
from app.services.articles import labels as article_labels

router = APIRouter(prefix="/api", tags=["Штатное расписание"])

Month = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}$")]
Headcount = Annotated[Decimal, Field(ge=0, le=100000, max_digits=7, decimal_places=2)]
Money = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]
Percent = Annotated[Decimal, Field(ge=0, le=10000, max_digits=7, decimal_places=2)]
Text = Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)]


class TermIn(BaseModel):
    valid_from: dt.date
    headcount: Headcount
    salary: Money
    bonus_percent: Percent = Decimal(0)


class PositionIn(BaseModel):
    cfo_id: int
    executor_id: int | None = None
    title: Text
    pl_item_id: int | None = None
    comment: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)] = ""


class PositionCreate(PositionIn):
    term: TermIn


class PositionUpdate(PositionIn):
    is_active: bool = True


class TermOut(BaseModel):
    id: int
    valid_from: dt.date
    headcount: Decimal
    salary: Decimal
    bonus_percent: Decimal
    fot: Decimal


class PersonOut(BaseModel):
    id: int
    full_name: str
    position: str
    salary: Decimal | None
    hired_on: dt.date | None
    fired_on: dt.date | None
    cfo_id: int | None
    cfo_name: str
    executor_name: str


class PositionOut(BaseModel):
    id: int
    cfo_id: int
    cfo_name: str
    executor_id: int | None
    executor_name: str
    title: str
    pl_item_id: int | None
    pl_item_name: str
    comment: str
    is_active: bool
    term: TermOut | None
    fot: Decimal
    vacancies: Decimal
    people: list[PersonOut]


class StaffOut(BaseModel):
    month: str
    can_edit: bool
    positions: list[PositionOut]
    unassigned: list[PersonOut]
    total_headcount: Decimal
    total_people: int
    total_fot: Decimal


def _scope(db: Session, user: User, organization_id: int) -> tuple[set[int] | None, set[int] | None]:
    root = cfo_scope(db, user, organization_id)
    return (branch_ids(db, root) if root is not None else None), executor_scope(db, user, organization_id)


def _month(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(f"{value}-01")
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Месяц — в виде ГГГГ-ММ") from None


def _term_out(term: StaffPositionTerm | None) -> TermOut | None:
    if term is None:
        return None
    return TermOut(id=term.id, valid_from=term.valid_from, headcount=term.headcount, salary=term.salary,
                   bonus_percent=term.bonus_percent, fot=service.fot(term))


@router.get("/organizations/{organization_id}/staff", response_model=StaffOut)
def get_staff(organization_id: int, user: CurrentUser, db: DbSession, month: Month,
              include_inactive: Annotated[bool, Query()] = False):
    get_organization_viewer(db, user, organization_id)
    cfos_scope, executors_scope = _scope(db, user, organization_id)
    first = _month(month)
    data = service.overview(db, organization_id, first, cfos_scope, executors_scope, include_inactive)
    cfos = {c.id: c for c in db.scalars(select(Cfo).where(Cfo.organization_id == organization_id))}
    executors = dict(db.execute(select(Executor.id, Executor.name).where(Executor.organization_id == organization_id)).all())
    articles = article_labels(db, organization_id)

    def person(p) -> PersonOut:
        e = p.employee
        return PersonOut(id=e.id, full_name=e.full_name, position=e.position, salary=p.salary, hired_on=e.hired_on,
                         fired_on=e.fired_on, cfo_id=e.cfo_id, cfo_name=cfos[e.cfo_id].name if e.cfo_id in cfos else "",
                         executor_name=executors.get(e.executor_id, "") if e.executor_id else "")

    positions = []
    for row in data.positions:
        p = row.position
        positions.append(PositionOut(
            id=p.id, cfo_id=p.cfo_id, cfo_name=cfos[p.cfo_id].name if p.cfo_id in cfos else "", executor_id=p.executor_id,
            executor_name=executors.get(p.executor_id, "") if p.executor_id else "", title=p.title,
            pl_item_id=p.pl_item_id, pl_item_name=articles.get(p.pl_item_id, "") if p.pl_item_id else "",
            comment=p.comment, is_active=p.is_active, term=_term_out(row.term), fot=row.fot, vacancies=row.vacancies,
            people=[person(x) for x in row.people]))
    order = {c.id: str(c.path) for c in cfos.values()}
    positions.sort(key=lambda x: (order.get(x.cfo_id, ""), x.title.lower()))
    can_edit = Perm.SUPERVISE in org_permissions(db, user, organization_id)
    return StaffOut(month=month, can_edit=can_edit, positions=positions, unassigned=[person(x) for x in data.unassigned],
                    total_headcount=sum((x.term.headcount for x in positions if x.term), Decimal(0)),
                    total_people=sum(len(x.people) for x in positions) + len(data.unassigned),
                    total_fot=sum((x.fot for x in positions), Decimal("0.00")))


def _position(db: Session, user: User, position_id: int, perm: Perm) -> StaffPosition:
    position = db.get(StaffPosition, position_id)
    if position is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Должность не найдена")
    try:
        if perm == Perm.VIEW:
            get_organization_viewer(db, user, position.organization_id)
        else:
            get_organization_for(db, user, position.organization_id, perm)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Должность не найдена") from None
        raise
    cfos_scope, executors_scope = _scope(db, user, position.organization_id)
    if (cfos_scope is not None and position.cfo_id not in cfos_scope) or \
            (executors_scope is not None and position.executor_id not in executors_scope):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Должность не найдена")
    return position


def _save(db: Session, position: StaffPosition, body: PositionIn, user: User) -> None:
    for key, value in body.model_dump(exclude={"term"}).items():
        setattr(position, key, value)
    position.updated_by = user.id
    try:
        with db.no_autoflush:
            service.validate(db, position)
    except service.StaffError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None


@router.post("/organizations/{organization_id}/staff-positions", status_code=201)
def create_position(organization_id: int, body: PositionCreate, user: CurrentUser, db: DbSession) -> dict:
    get_organization_for(db, user, organization_id, Perm.SUPERVISE)
    position = StaffPosition(organization_id=organization_id)
    db.add(position)
    _save(db, position, body, user)
    db.flush()
    t = body.term
    service.set_term(db, position, t.valid_from, t.headcount, t.salary, t.bonus_percent, user.id)
    db.commit()
    return {"id": position.id}


@router.put("/staff-positions/{position_id}")
def update_position(position_id: int, body: PositionUpdate, user: CurrentUser, db: DbSession) -> dict:
    position = _position(db, user, position_id, Perm.SUPERVISE)
    _save(db, position, body, user)
    for employee in db.scalars(select(Employee).where(Employee.staff_position_id == position.id)):
        employee.cfo_id = position.cfo_id  # сотрудники должности — в её ЦФО
    db.commit()
    return {"ok": True}


@router.delete("/staff-positions/{position_id}", status_code=204)
def delete_position(position_id: int, user: CurrentUser, db: DbSession) -> Response:
    position = _position(db, user, position_id, Perm.SUPERVISE)
    if db.scalar(select(func.count()).select_from(Employee).where(Employee.staff_position_id == position.id)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="На должности есть сотрудники — переведите их или уберите должность в архив")
    db.delete(position)
    db.commit()
    return Response(status_code=204)


@router.get("/staff-positions/{position_id}/terms", response_model=list[TermOut])
def list_terms(position_id: int, user: CurrentUser, db: DbSession):
    position = _position(db, user, position_id, Perm.VIEW)
    return [_term_out(t) for t in db.scalars(select(StaffPositionTerm).where(
        StaffPositionTerm.position_id == position.id).order_by(StaffPositionTerm.valid_from))]


@router.post("/staff-positions/{position_id}/terms", response_model=TermOut)
def add_term(position_id: int, body: TermIn, user: CurrentUser, db: DbSession):
    """Условия с месяца: ставки, оклад, надбавки (заменяют условия того же месяца)."""
    position = _position(db, user, position_id, Perm.SUPERVISE)
    term = service.set_term(db, position, body.valid_from, body.headcount, body.salary, body.bonus_percent, user.id)
    db.commit()
    db.refresh(term)
    return _term_out(term)


@router.delete("/staff-position-terms/{term_id}", status_code=204)
def delete_term(term_id: int, user: CurrentUser, db: DbSession) -> Response:
    term = db.get(StaffPositionTerm, term_id)
    if term is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Условия не найдены")
    _position(db, user, term.position_id, Perm.SUPERVISE)
    if db.scalar(select(func.count()).select_from(StaffPositionTerm).where(
            StaffPositionTerm.position_id == term.position_id)) <= 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Это единственные условия должности")
    db.delete(term)
    db.commit()
    return Response(status_code=204)


# --- План ФОТ на год по штатке (docs/TZ.md, раздел 33, «Детали 25.3») ---


class CostLine(BaseModel):
    fot: dict[int, Decimal]  # месяц → ФОТ без взносов
    insurance: dict[int, Decimal]
    total: dict[int, Decimal]  # ФОТ со взносами
    year_fot: Decimal
    year_insurance: Decimal
    year_total: Decimal


class FotPositionOut(CostLine):
    id: int
    title: str
    executor_name: str


class FotCfoOut(CostLine):
    cfo_id: int
    cfo_name: str
    positions: list[FotPositionOut]


class FotPlanOut(BaseModel):
    year: int
    cfos: list[FotCfoOut]
    total: CostLine


def _line(costs: list[dict]) -> dict:
    fot, insurance = {}, {}
    for months in costs:
        for month, cost in months.items():
            fot[month] = fot.get(month, Decimal("0.00")) + cost.fot
            insurance[month] = insurance.get(month, Decimal("0.00")) + cost.insurance
    total = {m: fot[m] + insurance.get(m, Decimal("0.00")) for m in fot}
    return {"fot": fot, "insurance": insurance, "total": total, "year_fot": sum(fot.values(), Decimal("0.00")),
            "year_insurance": sum(insurance.values(), Decimal("0.00")), "year_total": sum(total.values(), Decimal("0.00"))}


@router.get("/organizations/{organization_id}/staff/fot-plan", response_model=FotPlanOut)
def fot_plan(organization_id: int, user: CurrentUser, db: DbSession,
             year: Annotated[int, Query(ge=2000, le=2100)]):
    """ФОТ без взносов, взносы по тарифу юрлица и ФОТ со взносами по месяцам: должности, ЦФО, итог."""
    get_organization_viewer(db, user, organization_id)
    cfos_scope, executors_scope = _scope(db, user, organization_id)
    costs = service.year_costs(db, organization_id, year, cfos_scope, executors_scope)
    positions = {p.id: p for p in db.scalars(select(StaffPosition).where(StaffPosition.id.in_(list(costs))))}
    cfos = {c.id: c for c in db.scalars(select(Cfo).where(Cfo.organization_id == organization_id))}
    executors = dict(db.execute(select(Executor.id, Executor.name).where(Executor.organization_id == organization_id)).all())
    by_cfo: dict[int, list[int]] = {}
    for position_id, p in positions.items():
        by_cfo.setdefault(p.cfo_id, []).append(position_id)
    result = []
    for cfo_id, ids in sorted(by_cfo.items(), key=lambda kv: str(cfos[kv[0]].path) if kv[0] in cfos else ""):
        items = [FotPositionOut(id=i, title=positions[i].title,
                                executor_name=executors.get(positions[i].executor_id, "") if positions[i].executor_id else "",
                                **_line([costs[i]])) for i in sorted(ids, key=lambda i: positions[i].title.lower())]
        result.append(FotCfoOut(cfo_id=cfo_id, cfo_name=cfos[cfo_id].name if cfo_id in cfos else "", positions=items,
                                **_line([costs[i] for i in ids])))
    return FotPlanOut(year=year, cfos=result, total=CostLine(**_line(list(costs.values()))))
