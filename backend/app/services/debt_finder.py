"""Кредиты и лизинг из журнала (docs/TZ.md, раздел 36, «Детали 28.10»).

Программа просматривает проведённые операции с деньгами (счета 50, 51, 52, 55) и находит:
  • кредиты и займы — проводки со счетами 66 и 67: поступление на деньги — получение, списание — погашение;
    списание со статьёй ДДС, в названии которой есть «процент», — уплата процентов (и со счёта 91 тоже);
  • лизинг — оплаты контрагенту по договору вида «Лизинг», лизингодателю (в названии контрагента «лизинг»)
    или по статье ДДС со словом «лизинг».
Группа = юрлицо + вид + контрагент + договор. По каждой группе — факт по датам и прогноз до выбранного месяца:
  лизинг — обычный платёж (медиана последних трёх месяцев с оплатой) каждый месяц в обычное число;
  кредит — погашение как в среднем за последние три месяца с погашением, пока не кончится долг по журналу,
  проценты — как в последнем месяце, пропорционально остатку долга.
Из группы создаётся график (debt_schedules), который потом правится руками; «Обновить факт» заменяет строки
по сегодняшний день фактом из журнала, будущие строки не трогает.
"""

import calendar
import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.models import Account, Article, Contract, Counterparty, DebtSchedule, LegalEntity, Operation, Posting
from app.services import plan
from app.services.debts import LineIn

ZERO = Decimal("0")
CENT = Decimal("0.01")
MONEY_ROOTS = ("50", "51", "52", "55")
LOAN_ROOTS = ("66", "67")
INTEREST_WORDS = ("процент",)
LEASING_WORDS = ("лизинг",)


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


def _has(text: str | None, words: tuple[str, ...]) -> bool:
    low = (text or "").lower()
    return any(w in low for w in words)


@dataclass
class Fact:
    pay_date: dt.date
    draw: Decimal = ZERO
    principal: Decimal = ZERO
    interest: Decimal = ZERO


@dataclass
class Group:
    kind: str  # loan / leasing
    legal_entity_id: int
    counterparty_id: int | None
    contract_id: int | None
    facts: dict[dt.date, Fact] = field(default_factory=dict)
    balance: Decimal = ZERO  # основной долг по журналу (кредит: Кт − Дт счетов 66/67 без процентов)
    articles: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))  # вид суммы → статья ДДС → раз

    @property
    def key(self) -> str:
        return f"{self.kind}:{self.legal_entity_id}:{self.counterparty_id or 0}:{self.contract_id or 0}"

    def add(self, day: dt.date, what: str, amount: Decimal, article_id: int | None) -> None:
        fact = self.facts.setdefault(day, Fact(day))
        setattr(fact, what, getattr(fact, what) + amount)
        if article_id:
            self.articles[what][article_id] += 1


def _codes(db: Session) -> dict[int, str]:
    return dict(db.execute(select(Account.id, Account.code)).all())


def _under(code: str, roots: tuple[str, ...]) -> bool:
    return any(code == r or code.startswith(r + ".") for r in roots)


def _interest_account(db: Session) -> set[int]:
    """Процентные субсчета 66/67 (в названии «процент») — их сальдо не основной долг."""
    return {a.id for a in db.scalars(select(Account)) if _under(a.code, LOAN_ROOTS) and _has(a.name, INTEREST_WORDS)}


def find(db: Session, organization_id: int) -> list[Group]:
    """Группы кредитов и лизинга по проведённым операциям организации (без плана и ввода остатков — он только в долг)."""
    codes = _codes(db)
    interest_accounts = _interest_account(db)
    articles = {a.id: a for a in db.scalars(select(Article).where(Article.organization_id == organization_id))}
    leasing_contracts = {c.id for c in db.scalars(select(Contract).where(Contract.organization_id == organization_id,
                                                                         Contract.kind == "leasing"))}
    leasing_parties = {c.id for c in db.scalars(select(Counterparty).where(
        Counterparty.organization_id == organization_id,
        or_(*[Counterparty.name.ilike(f"%{w}%") for w in LEASING_WORDS])))}
    rows = db.execute(
        select(Posting, Operation.op_date, Operation.legal_entity_id, Operation.is_opening)
        .join(Operation, Operation.id == Posting.operation_id)
        .where(Operation.organization_id == organization_id, Operation.status == "posted",
               Operation.budget_version_id.is_(None))
        .order_by(Operation.op_date, Posting.id)
    ).all()
    groups: dict[tuple, Group] = {}

    def group(kind: str, entity: int, cp: int | None, contract: int | None) -> Group:
        key = (kind, entity, cp, contract)
        if key not in groups:
            groups[key] = Group(kind, entity, cp, contract)
        return groups[key]

    for p, day, entity, is_opening in rows:
        dt_code, ct_code = codes.get(p.debit_account_id, ""), codes.get(p.credit_account_id, "")
        cp = p.dt_counterparty_id or p.ct_counterparty_id
        contract = p.dt_contract_id or p.ct_contract_id
        # долг по кредиту — проводки по 66/67 (и ввод остатков), кроме процентов: начисления (корр. 91 и затраты)
        # и уплаты процентов (статья ДДС со словом «процент»), процентных субсчетов
        money_article = articles.get(p.ct_cash_flow_article_id or p.dt_cash_flow_article_id or 0)
        interest_move = (money_article is not None and _has(money_article.name, INTEREST_WORDS)) or any(
            _under(c, ("91", "20", "26", "44")) for c in (dt_code, ct_code))
        for code, account_id, sign in ((ct_code, p.credit_account_id, 1), (dt_code, p.debit_account_id, -1)):
            if _under(code, LOAN_ROOTS) and account_id not in interest_accounts and not interest_move:
                side_cp = p.ct_counterparty_id if sign > 0 else p.dt_counterparty_id
                side_contract = p.ct_contract_id if sign > 0 else p.dt_contract_id
                group("loan", entity, side_cp, side_contract).balance += sign * p.amount_rub
        if is_opening:
            continue
        inflow, outflow = _under(dt_code, MONEY_ROOTS), _under(ct_code, MONEY_ROOTS)
        if inflow == outflow:  # не деньги или перевод между своими деньгами
            continue
        other = ct_code if inflow else dt_code
        other_id = p.credit_account_id if inflow else p.debit_account_id
        article_id = p.dt_cash_flow_article_id if inflow else p.ct_cash_flow_article_id
        article = articles.get(article_id) if article_id else None
        is_interest = article is not None and _has(article.name, INTEREST_WORDS)
        if _under(other, LOAN_ROOTS):
            what = "draw" if inflow else ("interest" if is_interest or other_id in interest_accounts else "principal")
            group("loan", entity, cp, contract).add(day, what, p.amount_rub, article_id)
            continue
        if outflow and (contract in leasing_contracts or cp in leasing_parties
                        or (article is not None and _has(article.name, LEASING_WORDS))):
            group("leasing", entity, cp, contract).add(day, "principal", p.amount_rub, article_id)
            continue
        if outflow and is_interest and _under(other, ("91",)):
            group("loan", entity, cp, contract).add(day, "interest", p.amount_rub, article_id)
    # проценты без кредитора — к единственному кредиту юрлица
    for (kind, entity, cp, contract), g in list(groups.items()):
        if kind != "loan" or cp is not None or g.balance or any(f.draw or f.principal for f in g.facts.values()):
            continue
        loans = [x for (k, e, c, _), x in groups.items() if k == "loan" and e == entity and c is not None]
        if len(loans) == 1:
            target = loans[0]
            for f in g.facts.values():
                target.add(f.pay_date, "interest", f.interest, None)
            for article_id, n in g.articles["interest"].items():
                target.articles["interest"][article_id] += n
            del groups[(kind, entity, cp, contract)]
    # договоры лизинга без оплат — тоже в список (график заполнят руками)
    for c in db.scalars(select(Contract).where(Contract.id.in_(leasing_contracts))):
        group("leasing", c.legal_entity_id, c.counterparty_id, c.id)
    result = [g for g in groups.values() if g.facts or g.balance or g.kind == "leasing"]
    return sorted(result, key=lambda g: (g.kind, g.legal_entity_id, g.counterparty_id or 0, g.contract_id or 0))


# --- Прогноз ---


def _add_months(day: dt.date, months: int, pay_day: int) -> dt.date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    return dt.date(year, month, min(pay_day, calendar.monthrange(year, month)[1]))


def _monthly(facts: list[Fact], what: str) -> list[tuple[tuple[int, int], Decimal]]:
    sums: dict[tuple[int, int], Decimal] = defaultdict(lambda: ZERO)
    for f in facts:
        value = getattr(f, what)
        if value:
            sums[(f.pay_date.year, f.pay_date.month)] += value
    return sorted(sums.items())


def _pay_day(facts: list[Fact], what: str) -> int:
    days = [f.pay_date.day for f in facts if getattr(f, what)][-6:]
    return min(Counter(days).most_common(1)[0][0], 28) if days else 15


def _start(facts: list[Fact], today: dt.date) -> dt.date:
    """Первый месяц прогноза: следующий за сегодняшним, если в этом месяце платёж уже был, иначе этот."""
    paid_this_month = any(f.pay_date.year == today.year and f.pay_date.month == today.month
                          and (f.principal or f.interest) for f in facts)
    first = dt.date(today.year, today.month, 1)
    return _add_months(first, 1, 1) if paid_this_month else first


@dataclass
class Forecast:
    lines: list[LineIn]
    regular: Decimal | None  # обычный платёж (лизинг) или погашение в месяц (кредит)
    note: str


def forecast(g: Group, today: dt.date, horizon: dt.date) -> Forecast:
    facts = sorted((f for f in g.facts.values() if f.pay_date <= today), key=lambda f: f.pay_date)
    start = _start(facts, today)
    lines: list[LineIn] = []
    if g.kind == "leasing":
        months = _monthly(facts, "principal")[-3:]
        if not months:
            return Forecast([], None, "оплат нет — заполните график руками")
        regular = _q(Decimal(median([v for _, v in months])))
        day = _pay_day(facts, "principal")
        when = _add_months(start, 0, day)
        while when <= horizon:
            if when > today:
                lines.append(LineIn(pay_date=when, principal=regular))
            when = _add_months(when, 1, day)
        return Forecast(lines, regular, f"платёж {regular} в месяц, {day}-го числа")
    remaining = g.balance
    if remaining <= 0:
        return Forecast([], None, "долга по журналу нет — прогноз не нужен")
    recent = [v for (y, m), v in _monthly(facts, "principal")
              if (today.year - y) * 12 + today.month - m <= 6][-3:]
    if not recent:
        return Forecast([], None, f"долг {_q(remaining)}, но погашений за полгода нет — заполните график руками")
    regular = _q(sum(recent, ZERO) / len(recent))
    # процентов в месяц на рубль долга — по последнему месяцу с процентами
    interest_months = _monthly(facts, "interest")
    rate = ZERO
    if interest_months:
        (y, m), last_interest = interest_months[-1]
        debt_then = remaining + sum((f.principal - f.draw for f in facts if (f.pay_date.year, f.pay_date.month) >= (y, m)), ZERO)
        if debt_then > 0:
            rate = last_interest / debt_then
    day = _pay_day(facts, "principal")
    when = _add_months(start, 0, day)
    while remaining > 0 and when <= horizon:
        if when > today:
            principal = min(regular, remaining)
            lines.append(LineIn(pay_date=when, principal=_q(principal), interest=_q(remaining * rate)))
            remaining -= principal
        when = _add_months(when, 1, day)
    note = f"погашение {regular} в месяц, {day}-го числа"
    if remaining > 0:
        note += f"; к концу прогноза останется долг {_q(remaining)}"
    return Forecast(lines, regular, note)


def fact_lines(g: Group, today: dt.date) -> list[LineIn]:
    return [LineIn(pay_date=f.pay_date, draw=f.draw, principal=f.principal, interest=f.interest)
            for f in sorted(g.facts.values(), key=lambda f: f.pay_date) if f.pay_date <= today]


# --- Карточка графика ---


def title(db: Session, g: Group) -> str:
    cp = db.get(Counterparty, g.counterparty_id) if g.counterparty_id else None
    contract = db.get(Contract, g.contract_id) if g.contract_id else None
    what = "Лизинг" if g.kind == "leasing" else "Кредит"
    parts = [what, cp.name if cp else "без контрагента"]
    if contract:
        parts.append(f"№ {contract.number}")
    return " ".join(parts)[:255]


def guess_articles(db: Session, g: Group) -> dict[str, int | None]:
    """Статьи графика: самые частые статьи ДДС факта (если подходят для плана), ОПиУ — по словам в названии."""
    cf = {a.id: a for a, _ in plan.plan_articles(db, _org(db, g), "cf")}
    pl = [a for a, _ in plan.plan_articles(db, _org(db, g), "pl")]

    def best(what: str, words: tuple[str, ...], system_key: str | None) -> int | None:
        for article_id, _ in g.articles[what].most_common():
            if article_id in cf:
                return article_id
        for a in cf.values():
            if system_key and a.system_key == system_key:
                return a.id
        for a in cf.values():
            if all(w in a.name.lower() for w in words):
                return a.id
        return None

    def pl_by(words: tuple[str, ...]) -> int | None:
        return next((a.id for a in pl if any(w in a.name.lower() for w in words)), None)

    if g.kind == "leasing":
        return {"draw_article_id": None, "principal_article_id": best("principal", ("лизинг",), None),
                "interest_article_id": None, "pl_article_id": pl_by(LEASING_WORDS)}
    return {"draw_article_id": best("draw", ("получ",), "loan_in"),
            "principal_article_id": best("principal", ("погаш",), "loan_out"),
            "interest_article_id": best("interest", ("процент",), None),
            "pl_article_id": pl_by(INTEREST_WORDS)}


def _org(db: Session, g: Group) -> int:
    return db.get(LegalEntity, g.legal_entity_id).organization_id


def matches(s: DebtSchedule, g: Group) -> bool:
    """График уже заведён на эту группу: тот же вид, юрлицо и договор (без договора — тот же контрагент)."""
    if s.kind != g.kind or s.legal_entity_id != g.legal_entity_id:
        return False
    if g.contract_id is not None or s.contract_id is not None:
        return s.contract_id == g.contract_id
    return s.counterparty_id == g.counterparty_id


def group_of(db: Session, s: DebtSchedule) -> Group | None:
    return next((g for g in find(db, s.organization_id) if matches(s, g)), None)


def refresh_lines(s: DebtSchedule, g: Group | None, today: dt.date) -> list[LineIn]:
    """Строки графика: факт из журнала по сегодня включительно + прежние строки после сегодня."""
    facts = fact_lines(g, today) if g is not None else []
    future = [LineIn(pay_date=ln.pay_date, draw=ln.draw, principal=ln.principal, interest=ln.interest)
              for ln in s.lines if ln.pay_date > today]
    return facts + future
