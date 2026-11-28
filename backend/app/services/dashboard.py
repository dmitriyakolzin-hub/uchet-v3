"""Дашборд (docs/TZ.md, раздел 34): деньги — остатки, остаток по дням, поступления и выплаты по месяцам,
прогноз из платёжного календаря. Всё — через единый отбор проводок (ReportFilter.lines → select_lines), поэтому
цифры совпадают с отчётами и раскрываются той же расшифровкой (/reports/lines)."""

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.models import Account, BankAccount, Cfo
from app.services import calendar, reports
from app.services.reports import ReportFilter

ZERO = Decimal("0.00")
FORECAST_DAYS = 30


@dataclass
class Source:
    kind: str  # bank / cash
    ref_id: int | None
    name: str
    balance: Decimal


@dataclass
class MonthFlow:
    month: str  # YYYY-MM
    inflow: Decimal = ZERO
    outflow: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        return self.inflow - self.outflow


@dataclass
class Money:
    as_of: dt.date
    total: Decimal
    sources: list[Source]
    daily: list[tuple[dt.date, Decimal]]  # остаток на конец дня за период
    months: list[MonthFlow]
    forecast: list[tuple[dt.date, Decimal]] = field(default_factory=list)  # прогноз на 30 дней от сегодня
    first_gap: tuple[dt.date, Decimal] | None = None
    forecast_note: str = ""
    money_account_ids: list[int] = field(default_factory=list)


def _signed(lines):
    return case((lines.c.side == "debit", lines.c.amount_rub), else_=-lines.c.amount_rub)


def _months_back(end: dt.date, count: int) -> list[str]:
    year, month = end.year, end.month
    result = []
    for _ in range(count):
        result.append(f"{year:04d}-{month:02d}")
        month -= 1
        if month == 0:
            year, month = year - 1, 12
    return list(reversed(result))


def money(db: Session, f: ReportFilter, today: dt.date | None = None, forecast: bool = True) -> Money:
    """Деньги по фильтрам отчёта: f.date_from–f.date_to — период графика остатка; месяцы — 12 по концу периода."""
    today = today or dt.date.today()
    money_ids = reports.money_account_ids(db)
    cash_ids = set(db.scalars(select(Account.id).where(Account.code.like("50%"))))
    base = {"account_ids": money_ids, "exclude_corr_account_ids": money_ids}  # переводы между своими — не движение
    as_of = min(today, f.date_to)

    # остатки по источникам на сегодня (или на конец периода, если он раньше)
    lines = f.lines(date_to=as_of, account_ids=money_ids).subquery()  # с переводами: они двигают остаток счёта
    is_cash = lines.c.account_id.in_(cash_ids)
    rows = db.execute(select(is_cash, lines.c.bank_account, lines.c.cfo, func.coalesce(func.sum(_signed(lines)), 0))
                      .group_by(is_cash, lines.c.bank_account, lines.c.cfo)).all()
    bank: dict[int | None, Decimal] = {}
    cash: dict[int | None, Decimal] = {}
    for cash_flag, bank_account, cfo, amount in rows:
        if cash_flag:
            cash[cfo] = cash.get(cfo, ZERO) + Decimal(amount)
        else:
            bank[bank_account] = bank.get(bank_account, ZERO) + Decimal(amount)
    bank_names = dict(db.execute(select(BankAccount.id, BankAccount.name).where(
        BankAccount.organization_id == f.organization_id)).all())
    cfo_names = dict(db.execute(select(Cfo.id, Cfo.name).where(Cfo.organization_id == f.organization_id)).all())
    sources = [Source("bank", k, bank_names.get(k, "Расчётный счёт не указан"), v) for k, v in bank.items() if v]
    sources += [Source("cash", k, f"Касса — {cfo_names.get(k, 'без ЦФО')}", v) for k, v in cash.items() if v]
    sources.sort(key=lambda s: -abs(s.balance))
    total = sum((s.balance for s in sources), ZERO)

    # остаток по дням за период
    start = f.date_from
    before = f.lines(date_to=start - dt.timedelta(days=1), **base).subquery()
    opening = db.scalar(select(func.coalesce(func.sum(_signed(before)), 0))) or 0
    period = f.lines(date_from=start, date_to=f.date_to, **base).subquery()
    by_day = dict(db.execute(select(period.c.op_date, func.sum(_signed(period))).group_by(period.c.op_date)).all())
    daily, balance, day = [], Decimal(opening), start
    while day <= min(f.date_to, today):
        balance += Decimal(by_day.get(day, 0))
        daily.append((day, balance.quantize(Decimal("0.01"))))
        day += dt.timedelta(days=1)

    # поступления и выплаты по месяцам (12 месяцев, без ввода остатков)
    keys = _months_back(f.date_to, 12)
    first = dt.date(int(keys[0][:4]), int(keys[0][5:]), 1)
    flows = f.lines(date_from=first, date_to=f.date_to, opening=False, **base).subquery()
    month = func.to_char(flows.c.op_date, "YYYY-MM")
    months = {k: MonthFlow(k) for k in keys}
    for key, side, amount in db.execute(select(month, flows.c.side, func.sum(flows.c.amount_rub))
                                        .group_by(month, flows.c.side)).all():
        if key in months:
            if side == "debit":
                months[key].inflow += Decimal(amount)
            else:
                months[key].outflow += Decimal(amount)

    result = Money(as_of, total, sources, daily, list(months.values()), money_account_ids=money_ids)
    # прогноз — из платёжного календаря (по всей организации или юрлицу; ветка ЦФО и ЦФУ — без прогноза)
    if not forecast:
        result.forecast_note = "Прогноз платёжного календаря доступен без ограничения веткой ЦФО или ЦФУ"
    elif f.cfo_id is not None or f.executor_ids is not None:
        result.forecast_note = "Прогноз строится по всей организации или юрлицу — снимите фильтр ЦФО и ЦФУ"
    else:
        grid = calendar.grid(db, f.organization_id, today, today + dt.timedelta(days=FORECAST_DAYS),
                             calendar.Scope(legal_entity_id=f.legal_entity_id), today=today)
        result.forecast = [(d.date, d.closing) for d in grid.days]
        if grid.first_gap is not None:
            result.first_gap = (grid.first_gap.date, grid.first_gap.closing)
    return result
