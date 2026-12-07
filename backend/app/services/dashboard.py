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
    rows = db.execute(select(is_cash, lines.c.bank_account, lines.c.own_cfo, func.coalesce(func.sum(_signed(lines)), 0))
                      .group_by(is_cash, lines.c.bank_account, lines.c.own_cfo)).all()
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


# --- Расходы (шаг 26.2) ---

EXPENSE_SECTIONS = ("cost", "selling", "admin", "other_expense")  # себестоимость, коммерческие, управленческие, прочие
SECTION_TITLES = {"cost": "Себестоимость", "selling": "Коммерческие", "admin": "Управленческие",
                  "other_expense": "Прочие расходы"}
TOP = 10


@dataclass
class Share:
    key: str  # pl_item:ID / cfo:ID / cfo:none / other
    title: str
    amount: Decimal
    ref_id: int | None = None


@dataclass
class BudgetLine:
    article_id: int
    title: str
    plan: Decimal
    fact: Decimal

    @property
    def pct(self) -> Decimal | None:
        return None if not self.plan else (self.fact / self.plan * 100).quantize(Decimal("0.1"))


@dataclass
class Costs:
    months: list[dict]  # {"month": "YYYY-MM", раздел: сумма, "total": сумма}
    sections: list[tuple[str, str]]
    total: Decimal
    top: list[Share]
    by_cfo: list[Share]
    budget: list[BudgetLine]
    cfo_root: int | None
    reformation_ids: list[int] = field(default_factory=list)  # счёт 84 — без него расшифровка как в ОПиУ


def reformation_ids(db: Session) -> list[int]:
    """Счёт 84: проводки реформации баланса не входят в расходы (как в ОПиУ)."""
    return list(db.scalars(select(Account.id).where(Account.code == "84")))


def _expense_lines(db: Session, f: ReportFilter, date_from: dt.date, date_to: dt.date):
    """Строки расходов ОПиУ за период: без ввода остатков и реформации (корр. 84) — как в ОПиУ."""
    from app.models import Article

    reformation = reformation_ids(db)
    lines = f.lines(date_from=date_from, date_to=date_to, opening=False, exclude_corr_account_ids=reformation).subquery()
    signed = case((lines.c.side == "debit", lines.c.amount_rub), else_=-lines.c.amount_rub)  # расход — плюсом
    return lines, signed, Article


def costs(db: Session, f: ReportFilter) -> Costs:
    from app.models import Article
    from app.services.articles import labels as article_labels

    keys = _months_back(f.date_to, 12)
    first = dt.date(int(keys[0][:4]), int(keys[0][5:]), 1)
    lines, signed, _ = _expense_lines(db, f, first, f.date_to)
    expense = select(Article.id).where(Article.organization_id == f.organization_id,
                                       Article.pl_section.in_(EXPENSE_SECTIONS))
    month = func.to_char(lines.c.op_date, "YYYY-MM")
    by_month: dict[str, dict] = {k: {"month": k, **{s: ZERO for s in EXPENSE_SECTIONS}, "total": ZERO} for k in keys}
    for key, section, amount in db.execute(
            select(month, Article.pl_section, func.sum(signed)).join(Article, Article.id == lines.c.pl_item)
            .where(lines.c.pl_item.in_(expense)).group_by(month, Article.pl_section)).all():
        if key in by_month:
            by_month[key][section] += Decimal(amount)
            by_month[key]["total"] += Decimal(amount)

    # за период фильтра: статьи и ЦФО
    period, psigned, _ = _expense_lines(db, f, f.date_from, f.date_to)
    names = article_labels(db, f.organization_id)
    items = [(a, Decimal(v)) for a, v in db.execute(
        select(period.c.pl_item, func.sum(psigned)).where(period.c.pl_item.in_(expense))
        .group_by(period.c.pl_item)).all() if v]
    items.sort(key=lambda x: -x[1])
    total = sum((v for _, v in items), ZERO)
    top = [Share(f"pl_item:{a}", names.get(a, "?"), v, a) for a, v in items[:TOP]]
    rest = sum((v for _, v in items[TOP:]), ZERO)
    if rest:
        top.append(Share("other", f"Остальные статьи ({len(items) - TOP})", rest))

    # по ЦФО: подчинённые ЦФО фильтра (без фильтра — подчинённые единственного верхнего ЦФО)
    cfos = {c.id: c for c in db.scalars(select(Cfo).where(Cfo.organization_id == f.organization_id))}
    root = f.cfo_id
    if root is None:
        tops = [c.id for c in cfos.values() if c.parent_id is None]
        root = tops[0] if len(tops) == 1 else None
    buckets: dict[int | None, Decimal] = {}
    for cfo_id, v in db.execute(select(period.c.cfo, func.sum(psigned)).where(period.c.pl_item.in_(expense))
                                .group_by(period.c.cfo)).all():
        if not v:
            continue
        bucket = None
        if cfo_id in cfos:
            path = [int(i) for i in str(cfos[cfo_id].path).split(".")]
            if root is None:
                bucket = path[0]
            elif root in path:
                i = path.index(root)
                bucket = path[i + 1] if i + 1 < len(path) else root
        buckets[bucket] = buckets.get(bucket, ZERO) + Decimal(v)
    by_cfo = [Share(f"cfo:{k}" if k else "cfo:none",
                    (f"{cfos[k].name} — своё" if k == root and root is not None else cfos[k].name) if k in cfos
                    else "Без ЦФО", v, k) for k, v in buckets.items()]
    by_cfo.sort(key=lambda s: -s.amount)

    # исполнение бюджета: план (актуальный утверждённый) и факт по статьям расходов
    result = reports.plan_fact(db, f, "pl")
    total_key = result.columns[-1].key if hasattr(result, "columns") else None
    section = dict(db.execute(select(Article.id, Article.pl_section).where(
        Article.organization_id == f.organization_id)).all())
    budget = []
    for row in result.rows:
        if row["kind"] != "item" or not str(row["key"]).startswith("art:"):
            continue
        article_id = int(str(row["key"])[4:])
        if section.get(article_id) not in EXPENSE_SECTIONS:
            continue
        cell = row["values"].get(total_key) if total_key else None
        if not cell or not (cell["plan"] or cell["fact"]):
            continue
        budget.append(BudgetLine(article_id, names.get(article_id, row["title"]), -cell["plan"], -cell["fact"]))
    budget.sort(key=lambda b: -max(b.plan, b.fact))
    reformation = reformation_ids(db)
    return Costs(list(by_month.values()), [(s, SECTION_TITLES[s]) for s in EXPENSE_SECTIONS], total, top, by_cfo,
                 budget[:TOP], root, reformation)
