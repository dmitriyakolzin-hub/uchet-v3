"""Штатное расписание (docs/TZ.md, раздел 33, «Детали 25.2»): условия должности на месяц, ФОТ по штатке,
сотрудники на должностях и вакансии."""

import datetime as dt
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Article, Cfo, Employee, Executor, StaffPosition, StaffPositionTerm
from app.services.articles import is_group
from app.services.payroll import salary_on

ZERO = Decimal("0.00")


class StaffError(ValueError):
    pass


def month_start(value: dt.date) -> dt.date:
    return value.replace(day=1)


def month_end(value: dt.date) -> dt.date:
    return (value.replace(day=1) + dt.timedelta(days=32)).replace(day=1) - dt.timedelta(days=1)


def fot(term: StaffPositionTerm | None) -> Decimal:
    """ФОТ должности в месяц без взносов: ставки × оклад × (1 + надбавки %)."""
    if term is None:
        return ZERO
    value = term.headcount * term.salary * (1 + term.bonus_percent / 100)
    return value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def terms_on(db: Session, position_ids: list[int], month: dt.date) -> dict[int, StaffPositionTerm]:
    """Действующие на месяц условия: по каждой должности — последние с `valid_from` ≤ месяца."""
    result: dict[int, StaffPositionTerm] = {}
    if not position_ids:
        return result
    for term in db.scalars(select(StaffPositionTerm).where(
            StaffPositionTerm.position_id.in_(position_ids), StaffPositionTerm.valid_from <= month_start(month))
            .order_by(StaffPositionTerm.valid_from)):
        result[term.position_id] = term
    return result


def validate(db: Session, position: StaffPosition) -> None:
    cfo = db.get(Cfo, position.cfo_id) if position.cfo_id else None
    if cfo is None or cfo.organization_id != position.organization_id:
        raise StaffError("Выберите ЦФО этой организации")
    if position.executor_id is not None:
        executor = db.get(Executor, position.executor_id)
        if executor is None or executor.organization_id != position.organization_id:
            raise StaffError("ЦФУ не найден в этой организации")
    if position.pl_item_id is not None:
        article = db.get(Article, position.pl_item_id)
        if article is None or article.organization_id != position.organization_id or not article.is_pl:
            raise StaffError("Статья затрат — статья ОПиУ этой организации")
        if is_group(db, article.id):
            raise StaffError(f"«{article.name}» — группа статей, выберите подстатью")
    if not position.title.strip():
        raise StaffError("Укажите должность")


def set_term(db: Session, position: StaffPosition, valid_from: dt.date, headcount: Decimal, salary: Decimal,
             bonus_percent: Decimal, user_id: int) -> StaffPositionTerm:
    """Условия должности с месяца (заменяют условия этого же месяца)."""
    start = month_start(valid_from)
    term = db.scalar(select(StaffPositionTerm).where(StaffPositionTerm.position_id == position.id,
                                                     StaffPositionTerm.valid_from == start))
    if term is None:
        term = StaffPositionTerm(position_id=position.id, valid_from=start)
        db.add(term)
    term.headcount, term.salary, term.bonus_percent, term.updated_by = headcount, salary, bonus_percent, user_id
    return term


@dataclass
class PersonRow:
    employee: Employee
    salary: Decimal | None


@dataclass
class PositionRow:
    position: StaffPosition
    term: StaffPositionTerm | None
    people: list[PersonRow] = field(default_factory=list)

    @property
    def fot(self) -> Decimal:
        return fot(self.term)

    @property
    def vacancies(self) -> Decimal:
        headcount = self.term.headcount if self.term else Decimal(0)
        return max(headcount - len(self.people), Decimal(0))


@dataclass
class Overview:
    positions: list[PositionRow]
    unassigned: list[PersonRow]  # работают в месяце, но не привязаны к должности штатки


def overview(db: Session, organization_id: int, month: dt.date, cfo_ids: set[int] | None = None,
             executor_ids: set[int] | None = None, include_inactive: bool = False) -> Overview:
    """Штатка на месяц в пределах ветки ЦФО / ЦФУ (None — без ограничения)."""
    start, end = month_start(month), month_end(month)
    query = select(StaffPosition).where(StaffPosition.organization_id == organization_id)
    if not include_inactive:
        query = query.where(StaffPosition.is_active)
    if cfo_ids is not None:
        query = query.where(StaffPosition.cfo_id.in_(cfo_ids))
    if executor_ids is not None:
        query = query.where(StaffPosition.executor_id.in_(executor_ids))
    positions = list(db.scalars(query.order_by(StaffPosition.cfo_id, StaffPosition.title)))
    terms = terms_on(db, [p.id for p in positions], start)
    rows = {p.id: PositionRow(p, terms.get(p.id)) for p in positions}
    people = select(Employee).where(Employee.organization_id == organization_id, Employee.is_active,
                                    or_(Employee.hired_on.is_(None), Employee.hired_on <= end),
                                    or_(Employee.fired_on.is_(None), Employee.fired_on >= start))
    if cfo_ids is not None:
        people = people.where(Employee.cfo_id.in_(cfo_ids))
    if executor_ids is not None:
        people = people.where(Employee.executor_id.in_(executor_ids))
    unassigned = []
    for employee in db.scalars(people.order_by(Employee.full_name)):
        person = PersonRow(employee, salary_on(db, employee.id, end))
        if employee.staff_position_id in rows:
            rows[employee.staff_position_id].people.append(person)
        elif employee.staff_position_id is None:
            unassigned.append(person)
    return Overview(list(rows.values()), unassigned)
