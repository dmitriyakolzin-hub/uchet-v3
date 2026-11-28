"""Аномалии дашборда (docs/TZ.md, раздел 34, «Детали 26.3»): рост расхода к среднему, крупные платежи, возможные
дубли платежей, перерасход бюджета, старые черновики. Всё — через единый отбор проводок (ReportFilter.lines), поэтому
ограничения ветки ЦФО и ЦФУ действуют так же, как в отчётах; каждая аномалия раскрывается до операций или проводок."""

import datetime as dt
from dataclasses import dataclass, field, replace
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.models import Article, Counterparty, Operation, Organization, Posting
from app.services import reports
from app.services.dashboard import EXPENSE_SECTIONS, ZERO, _expense_lines, _months_back
from app.services.reports import ReportFilter

# Стандартные пороги (решение владельца 1 а); финансовый директор меняет их в настройках
DEFAULTS: dict[str, int] = {
    "growth_pct": 30,  # расход статьи в последнем месяце больше среднего за 3 предыдущих на столько процентов
    "growth_min": 10000,  # и не меньше чем на столько рублей (мелкие статьи не шумят)
    "large_payment": 500000,  # выплата от этой суммы
    "duplicate_days": 3,  # та же сумма тому же контрагенту в пределах стольких дней
    "overrun_pct": 10,  # факт больше плана на столько процентов
    "draft_days": 14,  # черновик создан столько дней назад и не проведён
}
TITLES = {
    "growth_pct": "Рост расхода к среднему за 3 месяца, %",
    "growth_min": "…и не меньше чем на, ₽",
    "large_payment": "Крупный платёж от, ₽",
    "duplicate_days": "Возможный дубль: та же сумма тому же контрагенту в пределах, дней",
    "overrun_pct": "Перерасход бюджета больше, %",
    "draft_days": "Черновик не проведён дольше, дней",
}
KINDS = {
    "growth": "Рост расхода",
    "large": "Крупный платёж",
    "duplicate": "Возможный дубль платежа",
    "overrun": "Перерасход бюджета",
    "draft": "Старый черновик",
}
LIMIT = 50  # аномалий одного вида


def settings(org: Organization) -> dict[str, int]:
    return {**DEFAULTS, **{k: int(v) for k, v in (org.anomaly_settings or {}).items() if k in DEFAULTS}}


def validate(values: dict) -> dict[str, int]:
    result = {}
    for key, value in values.items():
        if key not in DEFAULTS:
            raise ValueError(f"Неизвестный порог «{key}»")
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"«{TITLES[key]}»: нужно целое число не меньше нуля")
        result[key] = value
    return result


@dataclass
class Anomaly:
    kind: str
    title: str
    detail: str
    amount: Decimal
    date: dt.date | None = None
    operation_ids: list[int] = field(default_factory=list)
    drill: dict | None = None  # параметры /reports/lines (поверх фильтров дашборда)
    operation_numbers: list[int] = field(default_factory=list)


@dataclass
class Result:
    settings: dict[str, int]
    items: list[Anomaly]
    counts: dict[str, int]


def _money(v: Decimal) -> str:
    return f"{v:,.2f}".replace(",", " ").replace(".", ",")


def _month_bounds(key: str) -> tuple[dt.date, dt.date]:
    y, m = int(key[:4]), int(key[5:])
    first = dt.date(y, m, 1)
    nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
    return first, nxt - dt.timedelta(days=1)


def _growth(db: Session, f: ReportFilter, s: dict) -> list[Anomaly]:
    keys = _months_back(f.date_to, 4)
    first, _ = _month_bounds(keys[0])
    lines, signed, _ = _expense_lines(db, f, first, f.date_to)
    expense = select(Article.id).where(Article.organization_id == f.organization_id,
                                       Article.pl_section.in_(EXPENSE_SECTIONS))
    month = func.to_char(lines.c.op_date, "YYYY-MM")
    by_article: dict[int, dict[str, Decimal]] = {}
    for article_id, key, amount in db.execute(select(lines.c.pl_item, month, func.sum(signed))
                                              .where(lines.c.pl_item.in_(expense))
                                              .group_by(lines.c.pl_item, month)).all():
        by_article.setdefault(article_id, {})[key] = Decimal(amount)
    names = _labels(db, f.organization_id)
    last = keys[-1]
    month_from, _ = _month_bounds(last)
    month_to = f.date_to
    result = []
    for article_id, values in by_article.items():
        fact = values.get(last, ZERO)
        avg = (sum((values.get(k, ZERO) for k in keys[:-1]), ZERO) / 3).quantize(Decimal("0.01"))
        if avg <= 0 or fact <= 0:
            continue
        growth = (fact - avg) / avg * 100
        if growth >= s["growth_pct"] and fact - avg >= s["growth_min"]:
            result.append(Anomaly(
                "growth", names.get(article_id, "?"),
                f"{_money(fact)} за {month_from:%m.%Y} — на {growth:.0f} % больше среднего за 3 месяца ({_money(avg)})",
                fact - avg, month_to,
                drill={"a": f"pl_item:{article_id}", "date_from": month_from.isoformat(),
                       "date_to": month_to.isoformat(), "pl_section": list(EXPENSE_SECTIONS)}))
    result.sort(key=lambda a: -a.amount)
    return result


def _payments(db: Session, f: ReportFilter):
    """Выплаты за период по операциям: операция → (дата, сумма, контрагент)."""
    money_ids = reports.money_account_ids(db)
    lines = f.lines(date_from=f.date_from, date_to=f.date_to, account_ids=money_ids, side="credit", opening=False,
                    exclude_corr_account_ids=money_ids).subquery()
    rows = db.execute(
        select(lines.c.operation_id, lines.c.op_date, Posting.dt_counterparty_id, func.sum(lines.c.amount_rub))
        .join(Posting, Posting.id == lines.c.posting_id)
        .group_by(lines.c.operation_id, lines.c.op_date, Posting.dt_counterparty_id)).all()
    return [(op, day, cp, Decimal(amount)) for op, day, cp, amount in rows]


def _labels(db: Session, organization_id: int) -> dict[int, str]:
    from app.services.articles import labels

    return labels(db, organization_id)


def _ops(db: Session, ids) -> dict[int, Operation]:
    return {o.id: o for o in db.scalars(select(Operation).where(Operation.id.in_(list(ids))))} if ids else {}


def _cp_names(db: Session, ids) -> dict[int, str]:
    ids = [i for i in ids if i]
    return dict(db.execute(select(Counterparty.id, Counterparty.name).where(Counterparty.id.in_(ids))).all()) if ids else {}


def _large(db: Session, f: ReportFilter, s: dict, payments) -> list[Anomaly]:
    per_op: dict[int, tuple[dt.date, Decimal, set]] = {}
    for op, day, cp, amount in payments:
        d, total, cps = per_op.get(op, (day, ZERO, set()))
        cps.add(cp)
        per_op[op] = (d, total + amount, cps)
    big = {op: v for op, v in per_op.items() if v[1] >= s["large_payment"] and v[1] > 0}
    ops = _ops(db, big)
    names = _cp_names(db, {c for _, _, cps in big.values() for c in cps})
    result = []
    for op_id, (day, total, cps) in big.items():
        op = ops[op_id]
        who = ", ".join(sorted(names[c] for c in cps if c in names)) or "контрагент не указан"
        result.append(Anomaly("large", f"№ {op.number} от {day:%d.%m.%Y}", f"{who}: {_money(total)}. {op.description}".strip(),
                              total, day, [op_id]))
    result.sort(key=lambda a: -a.amount)
    return result


def _duplicates(db: Session, f: ReportFilter, s: dict, payments) -> list[Anomaly]:
    groups: dict[tuple[int, Decimal], list[tuple[dt.date, int]]] = {}
    for op, day, cp, amount in payments:
        if cp and amount > 0:
            groups.setdefault((cp, amount), []).append((day, op))
    pairs = []
    for (cp, amount), items in groups.items():
        items.sort()
        used: set[int] = set()
        for i, (day, op) in enumerate(items):
            if op in used:
                continue
            twins = [o for d, o in items[i + 1:] if o != op and (d - day).days <= s["duplicate_days"]]
            if twins:
                cluster = [op, *twins]
                used.update(cluster)
                pairs.append((cp, amount, day, cluster))
    ops = _ops(db, {o for *_, cluster in pairs for o in cluster})
    names = _cp_names(db, {cp for cp, *_ in pairs})
    result = []
    for cp, amount, day, cluster in pairs:
        numbers = ", ".join(f"№ {ops[o].number} от {ops[o].op_date:%d.%m}" for o in sorted(cluster, key=lambda o: ops[o].op_date))
        result.append(Anomaly("duplicate", names.get(cp, "?"), f"{_money(amount)} — {len(cluster)} раза: {numbers}",
                              amount, day, sorted(cluster, key=lambda o: ops[o].op_date)))
    result.sort(key=lambda a: -a.amount)
    return result


def _overrun(db: Session, f: ReportFilter, s: dict) -> list[Anomaly]:
    result_pf = reports.plan_fact(db, f, "pl")
    total_key = result_pf.columns[-1].key
    section = dict(db.execute(select(Article.id, Article.pl_section).where(
        Article.organization_id == f.organization_id)).all())
    names = _labels(db, f.organization_id)
    result = []
    for row in result_pf.rows:
        key = str(row["key"])
        if row["kind"] != "item" or not key.startswith("art:"):
            continue
        article_id = int(key[4:])
        if section.get(article_id) not in EXPENSE_SECTIONS:
            continue
        cell = row["values"].get(total_key)
        if not cell:
            continue
        plan, fact = -cell["plan"], -cell["fact"]  # расходы в ОПиУ — минусом
        if plan > 0 and fact > plan * (1 + Decimal(s["overrun_pct"]) / 100):
            pct = (fact / plan * 100).quantize(Decimal("1"))
            result.append(Anomaly("overrun", names.get(article_id, row["title"]),
                                  f"факт {_money(fact)} при плане {_money(plan)} — {pct} % плана",
                                  fact - plan, f.date_to,
                                  drill={"a": f"pl_item:{article_id}", "pl_section": list(EXPENSE_SECTIONS)}))
    result.sort(key=lambda a: -a.amount)
    return result


def _drafts(db: Session, f: ReportFilter, s: dict, now: dt.datetime) -> list[Anomaly]:
    """Черновики старше порога — за любой период, в границах ветки ЦФО/ЦФУ и юрлица фильтра."""
    lines = replace(f, with_drafts=True, plan_versions=None).lines()
    c = lines.selected_columns
    ids = select(c.operation_id).where(c.status == "draft").distinct().scalar_subquery()
    border = now - dt.timedelta(days=s["draft_days"])
    ops = db.scalars(select(Operation).where(Operation.id.in_(ids), Operation.created_at < border)
                     .order_by(Operation.created_at)).all()
    totals = dict(db.execute(select(Posting.operation_id, func.sum(Posting.amount_rub))
                             .where(Posting.operation_id.in_([o.id for o in ops])).group_by(Posting.operation_id)).all()) if ops else {}
    result = []
    for op in ops:
        days = (now - op.created_at).days
        result.append(Anomaly("draft", f"№ {op.number} от {op.op_date:%d.%m.%Y}",
                              f"создан {days} дн. назад. {op.description}".strip(), Decimal(totals.get(op.id) or 0),
                              op.op_date, [op.id]))
    return result


def build(db: Session, f: ReportFilter, org: Organization, now: dt.datetime | None = None) -> Result:
    now = now or dt.datetime.now(dt.timezone.utc)
    s = settings(org)
    payments = _payments(db, f)
    found = {
        "growth": _growth(db, f, s),
        "large": _large(db, f, s, payments),
        "duplicate": _duplicates(db, f, s, payments),
        "overrun": _overrun(db, f, s) if f.plan_versions is None else [],
        "draft": _drafts(db, f, s, now),
    }
    counts = {k: len(v) for k, v in found.items()}
    ops = _ops(db, {i for v in found.values() for a in v[:LIMIT] for i in a.operation_ids})
    for v in found.values():
        for a in v[:LIMIT]:
            a.operation_numbers = [ops[i].number for i in a.operation_ids]
    items = [a for v in found.values() for a in v[:LIMIT]]
    return Result(s, items, counts)
