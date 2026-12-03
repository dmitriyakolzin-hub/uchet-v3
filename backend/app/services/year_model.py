"""«Модель года» (docs/TZ.md, раздел 36, «Детали 28.3»): план версии бюджета одним деревом по месяцам —
ОПиУ, ДДС, остаток денег на конец месяца и долг по графикам кредитов и лизинга.

ОПиУ и ДДС — те же отчёты (reports.pl / reports.dds) по плановым операциям версии, поэтому цифры совпадают
с «План/факт» и «Управленческим». Остаток денег: начало — фактический остаток на день перед первым месяцем
(если этот день ещё не наступил — на сегодня), дальше — плюс чистый плановый денежный поток месяца.
Долг — остаток основного долга по каждому действующему графику на конец месяца.
"""

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Budget, BudgetVersion, DebtSchedule
from app.models.debt import DEBT_KINDS
from app.services import debts, reports
from app.services.reports import ReportFilter

ZERO = Decimal("0.00")
SKIP_DDS = {"opening", "closing", "moves", "opening_entries"}  # остатки считаются здесь, перемещения гасятся


@dataclass
class Row:
    key: str
    title: str
    kind: str  # block / section / group / item / item_group / total / balance
    values: dict[str, Decimal]
    parent: str | None = None
    level: int = 0
    negative: list[str] = field(default_factory=list)  # месяцы с отрицательным остатком (кассовый разрыв)


@dataclass
class Model:
    columns: list[reports.Column]
    rows: list[Row]
    cash_date: dt.date  # на какой день взят фактический остаток денег


def _month_end(year: int, month: int) -> dt.date:
    return (dt.date(year + month // 12, month % 12 + 1, 1)) - dt.timedelta(days=1)


def _nest(result: list[Row], report_rows, block: str, prefix: str, skip: set[str] = frozenset()) -> None:
    """Строки отчёта → дерево: у строки статьи-подстатьи есть parent из отчёта; остальные вкладываются
    в ближайшую строку выше с меньшим уровнем (раздел → статьи), разделы и итоги — в блок."""
    stack: list[tuple[int, str]] = []
    made: dict[str, Row] = {}
    for r in report_rows:
        if r.key in skip:
            continue
        if r.kind == "title":  # ДДС: заголовок вида деятельности — узел, его «Сальдо» придёт после строк
            key = f"{prefix}:act:{r.key.split(':', 1)[1]}"
            made[key] = Row(key, r.title, "section", {}, block, 1)
            result.append(made[key])
            stack = [(0, key)]
            continue
        key = f"{prefix}:{r.key}"
        if key in made:  # «Сальдо: …» — значения узла вида деятельности
            made[key].values = dict(r.values)
            stack = []
            continue
        if r.kind in ("total", "balance"):
            parent, level = block, 1
            stack = []
        elif r.parent:
            parent, level = f"{prefix}:{r.parent}", None
        else:
            while stack and stack[-1][0] >= r.level:
                stack.pop()
            parent = stack[-1][1] if stack else block
            level = None
        if level is None:
            level = next((x.level for x in result if x.key == parent), 0) + 1
        result.append(Row(key, r.title, r.kind, dict(r.values), parent, level))
        if r.kind in ("section", "group", "item_group") and not r.parent:
            stack.append((r.level, key))


def _cash_balance(db: Session, organization_id: int, day: dt.date) -> Decimal:
    f = ReportFilter(organization_id=organization_id, date_from=day, date_to=day)
    lines = f.lines(date_to=day, account_ids=reports.money_account_ids(db)).subquery()
    signed = case((lines.c.side == "debit", lines.c.amount_rub), else_=-lines.c.amount_rub)
    return Decimal(db.scalar(select(func.coalesce(func.sum(signed), 0)).select_from(lines))) + ZERO


def build(db: Session, version: BudgetVersion, today: dt.date | None = None) -> Model:
    today = today or dt.date.today()
    budget = db.get(Budget, version.budget_id)
    months = sorted(budget.months)
    start, end = dt.date(budget.year, months[0], 1), _month_end(budget.year, months[-1])
    plan_filter = ReportFilter(organization_id=budget.organization_id, date_from=start, date_to=end,
                               plan_versions=tuple((f"{budget.year}-{m:02d}", version.id) for m in months))
    pl = reports.pl(db, plan_filter)
    cf = reports.dds(db, plan_filter)
    columns = pl.columns
    month_keys = [c.key for c in columns if c.key != "total"]
    rows: list[Row] = []

    rows.append(Row("pl", "ОПиУ — план", "block", next((dict(r.values) for r in pl.rows if r.key == "net"), {})))
    _nest(rows, pl.rows, "pl", "pl")
    net_flow = next((dict(r.values) for r in cf.rows if r.key == "net"), {})
    rows.append(Row("cf", "ДДС — план", "block", net_flow))
    _nest(rows, cf.rows, "cf", "cf", SKIP_DDS)

    # деньги: фактический остаток + плановый поток
    cash_date = min(start - dt.timedelta(days=1), today)
    balance = _cash_balance(db, budget.organization_id, cash_date)
    opening, closing, negative = {}, {}, []
    for key in month_keys:
        opening[key] = balance
        balance += net_flow.get(key, ZERO)
        closing[key] = balance
        if balance < 0:
            negative.append(key)
    opening["total"], closing["total"] = opening[month_keys[0]], closing[month_keys[-1]]
    rows.append(Row("cash", "Деньги", "block", closing, negative=negative))
    rows.append(Row("cash:opening", f"Остаток на начало (факт на {cash_date:%d.%m.%Y} + план)", "balance", opening,
                    "cash", 1))
    rows.append(Row("cash:net", "Чистый денежный поток (план)", "item", net_flow, "cash", 1))
    rows.append(Row("cash:closing", "Остаток на конец месяца", "balance", closing, "cash", 1, negative))

    # долг по графикам
    schedules = list(db.scalars(select(DebtSchedule).where(
        DebtSchedule.organization_id == budget.organization_id, DebtSchedule.is_active)
        .order_by(DebtSchedule.kind, DebtSchedule.name)))
    schedules = [s for s in schedules if s.lines]
    if schedules:
        total: dict[str, Decimal] = {k: ZERO for k in month_keys}
        detail: list[Row] = []
        for s in schedules:
            debt = {}
            for key in month_keys:
                year, month = (int(x) for x in key.split("-"))
                debt[key] = debts.debt_at(s, _month_end(year, month))
                total[key] += debt[key]
            debt["total"] = debt[month_keys[-1]]
            paid: dict[str, Decimal] = {k: ZERO for k in month_keys}
            interest: dict[str, Decimal] = {k: ZERO for k in month_keys}
            for ln in s.lines:
                key = f"{ln.pay_date:%Y-%m}"
                if key in paid:
                    paid[key] += ln.principal
                    interest[key] += ln.interest
            paid["total"], interest["total"] = sum(paid.values(), ZERO), sum(interest.values(), ZERO)
            key = f"debt:{s.id}"
            detail.append(Row(key, f"{s.name} ({DEBT_KINDS[s.kind].lower()}): долг на конец месяца", "group", debt,
                              "debt", 1))
            detail.append(Row(f"{key}:paid", "лизинговый платёж" if s.kind == "leasing" else "погашение основного долга",
                              "item", paid, key, 2))
            detail.append(Row(f"{key}:interest", "проценты", "item", interest, key, 2))
        total["total"] = total[month_keys[-1]]
        rows.append(Row("debt", "Кредиты и лизинг: долг на конец месяца", "block", total))
        rows.extend(detail)
    return Model(columns=columns, rows=rows, cash_date=cash_date)
