"""Аренда из журнала (docs/TZ.md, раздел 36, «Детали 28.11»): регламентные операции начисления и периодические платежи.

Начисление аренды — проведённая операция, где дебет — статья ОПиУ «аренды» (статья, в названии которой или в названии
вышестоящей статьи есть «аренд»), а кредит — не деньги (обычно Дт 44 [ЦФО] — Кт 60.01 [арендодатель]).
  • Регламентная операция: юрлицо + арендодатель + договор + статья. Образец — все проводки последнего месяца
    с начислением (по всем ЦФО), число — обычное число начисления, действует с месяца после последнего начисления.
  • Периодический платёж: юрлицо + арендодатель + договор. Сумма — медиана оплат арендодателю за последние три месяца
    с оплатой (иначе — начисление последнего месяца), число, расчётный счёт и статья ДДС — как в оплатах.
"""

import datetime as dt
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, Article, Contract, ContractPayment, Counterparty, Operation, Posting, RoutineRule
from app.models.journal import ANALYTIC_COLUMNS, analytic_column
from app.services.articles import is_group, subtree_ids

ZERO = Decimal("0")
CENT = Decimal("0.01")
MONEY_ROOTS = ("50", "51", "52", "55")
RENT_WORDS = ("аренд",)


def _q(value: Decimal) -> Decimal:
    return value.quantize(CENT, ROUND_HALF_UP)


def _under(code: str, roots: tuple[str, ...]) -> bool:
    return any(code == r or code.startswith(r + ".") for r in roots)


def next_month(day: dt.date) -> dt.date:
    return dt.date(day.year + day.month // 12, day.month % 12 + 1, 1)


def rent_articles(db: Session, organization_id: int) -> set[int]:
    roots = [a.id for a in db.scalars(select(Article).where(Article.organization_id == organization_id, Article.is_pl))
             if any(w in a.name.lower() for w in RENT_WORDS)]
    result: set[int] = set()
    for article_id in roots:
        result |= set(subtree_ids(db, article_id))
    return result


def posting_template(p: Posting) -> dict:
    """Проводка в образце регламентной операции (как routines.template_of)."""
    item = {"debit_account_id": p.debit_account_id, "credit_account_id": p.credit_account_id,
            "amount": str(p.amount) if p.amount is not None else None, "currency_id": p.currency_id,
            "quantity": str(p.quantity) if p.quantity is not None else None}
    for side in ("debit", "credit"):
        item[side] = {kind: getattr(p, analytic_column(side, kind)) for kind in ANALYTIC_COLUMNS
                      if getattr(p, analytic_column(side, kind)) is not None}
    return item


@dataclass
class RuleCandidate:
    legal_entity_id: int
    counterparty_id: int | None
    contract_id: int | None
    article_id: int
    months: dict[tuple[int, int], Decimal] = field(default_factory=lambda: defaultdict(lambda: ZERO))
    last_postings: list[Posting] = field(default_factory=list)  # проводки последнего месяца
    last_month: tuple[int, int] = (0, 0)
    days: list[int] = field(default_factory=list)
    cfos: set[int] = field(default_factory=set)

    @property
    def key(self) -> str:
        return f"rule:{self.legal_entity_id}:{self.counterparty_id or 0}:{self.contract_id or 0}:{self.article_id}"

    @property
    def last_amount(self) -> Decimal:
        return self.months.get(self.last_month, ZERO)

    @property
    def day(self) -> int:
        """Обычное число начисления; конец месяца — 31 (в коротком месяце — последний день)."""
        if not self.days:
            return 31
        day = Counter(self.days[-6:]).most_common(1)[0][0]
        return 31 if day >= 28 else day

    @property
    def valid_from(self) -> dt.date:
        return next_month(dt.date(*self.last_month, 1))


@dataclass
class PaymentCandidate:
    legal_entity_id: int
    counterparty_id: int | None
    contract_id: int | None
    accrued_last: Decimal = ZERO  # начислено за последний месяц с начислением (все статьи аренды)
    accrued_month: tuple[int, int] = (0, 0)
    paid: dict[tuple[int, int], Decimal] = field(default_factory=lambda: defaultdict(lambda: ZERO))
    pay_days: list[int] = field(default_factory=list)
    bank_accounts: Counter = field(default_factory=Counter)
    articles: Counter = field(default_factory=Counter)
    cfos: Counter = field(default_factory=Counter)

    @property
    def key(self) -> str:
        return f"pay:{self.legal_entity_id}:{self.counterparty_id or 0}:{self.contract_id or 0}"

    @property
    def amount(self) -> Decimal:
        recent = [v for _, v in sorted(self.paid.items())[-3:]]
        return _q(Decimal(median(recent))) if recent else self.accrued_last

    @property
    def day(self) -> int:
        return Counter(self.pay_days[-6:]).most_common(1)[0][0] if self.pay_days else 5


@dataclass
class Found:
    rules: list[RuleCandidate]
    payments: list[PaymentCandidate]


def find(db: Session, organization_id: int) -> Found:
    rent = rent_articles(db, organization_id)
    if not rent:
        return Found([], [])
    codes = dict(db.execute(select(Account.id, Account.code)).all())
    rows = db.execute(
        select(Posting, Operation.op_date, Operation.legal_entity_id)
        .join(Operation, Operation.id == Posting.operation_id)
        .where(Operation.organization_id == organization_id, Operation.status == "posted",
               Operation.budget_version_id.is_(None), ~Operation.is_opening)
        .order_by(Operation.op_date, Posting.id)
    ).all()
    rules: dict[tuple, RuleCandidate] = {}
    payments: dict[tuple, PaymentCandidate] = {}
    accruals: list[tuple] = []
    for p, day, entity in rows:
        if p.dt_pl_article_id in rent and not _under(codes.get(p.credit_account_id, ""), MONEY_ROOTS):
            cp, contract = p.ct_counterparty_id, p.ct_contract_id
            r = rules.setdefault((entity, cp, contract, p.dt_pl_article_id),
                                 RuleCandidate(entity, cp, contract, p.dt_pl_article_id))
            month = (day.year, day.month)
            if month > r.last_month:
                r.last_month, r.last_postings = month, []
            if month == r.last_month:
                r.last_postings.append(p)
            r.months[month] += p.amount_rub
            r.days.append(day.day)
            if p.dt_cfo_id:
                r.cfos.add(p.dt_cfo_id)
            accruals.append((entity, cp, contract, month, p.amount_rub, p.dt_cfo_id))
    parties = {(e, cp, c) for e, cp, c, _ in rules}
    for entity, cp, contract, month, amount, cfo in accruals:
        pc = payments.setdefault((entity, cp, contract), PaymentCandidate(entity, cp, contract))
        if month > pc.accrued_month:
            pc.accrued_month, pc.accrued_last = month, ZERO
        if month == pc.accrued_month:
            pc.accrued_last += amount
        if cfo:
            pc.cfos[cfo] += amount
    # оплаты арендодателю: Дт расчётов [арендодатель] — Кт денег
    for p, day, entity in rows:
        if not _under(codes.get(p.credit_account_id, ""), MONEY_ROOTS) or _under(codes.get(p.debit_account_id, ""), MONEY_ROOTS):
            continue
        key = (entity, p.dt_counterparty_id, p.dt_contract_id)
        if p.dt_counterparty_id is None or key not in parties:
            key = next((k for k in parties if k[0] == entity and k[1] == p.dt_counterparty_id and p.dt_counterparty_id), None)
            if key is None:
                continue
        pc = payments[key]
        pc.paid[(day.year, day.month)] += p.amount_rub
        pc.pay_days.append(day.day)
        if p.ct_bank_account_id:
            pc.bank_accounts[p.ct_bank_account_id] += 1
        if p.ct_cash_flow_article_id:
            pc.articles[p.ct_cash_flow_article_id] += 1
    return Found(sorted(rules.values(), key=lambda r: (r.counterparty_id or 0, r.article_id)),
                 sorted(payments.values(), key=lambda p: (p.counterparty_id or 0, p.contract_id or 0)))


# --- Что уже заведено ---


def rule_exists(rules: list[RoutineRule], c: RuleCandidate) -> RoutineRule | None:
    """Правило на тот же арендодатель + договор + статью у того же юрлица (по образцу)."""
    for rule in rules:
        if rule.legal_entity_id != c.legal_entity_id:
            continue
        for p in rule.template.get("postings", []):
            if (p.get("debit", {}).get("pl_item") == c.article_id
                    and p.get("credit", {}).get("counterparty") == c.counterparty_id
                    and p.get("credit", {}).get("contract") == c.contract_id):
                return rule
    return None


def payment_exists(terms: list[ContractPayment], c: PaymentCandidate) -> ContractPayment | None:
    for t in terms:
        if t.legal_entity_id != c.legal_entity_id or (t.valid_to is not None and t.valid_to < dt.date.today()):
            continue
        if c.contract_id is not None and t.contract_id == c.contract_id:
            return t
        if c.contract_id is None and t.contract_id is None and t.counterparty_id == c.counterparty_id:
            return t
    return None


# --- Заведение ---


def names(db: Session, organization_id: int) -> tuple[dict, dict, dict]:
    cps = dict(db.execute(select(Counterparty.id, Counterparty.name).where(Counterparty.organization_id == organization_id)).all())
    contracts = dict(db.execute(select(Contract.id, Contract.number).where(Contract.organization_id == organization_id)).all())
    arts = dict(db.execute(select(Article.id, Article.name).where(Article.organization_id == organization_id)).all())
    return cps, contracts, arts


def rule_name(c: RuleCandidate, cps: dict, contracts: dict, arts: dict) -> str:
    parts = [arts.get(c.article_id, "Аренда"), cps.get(c.counterparty_id, "без арендодателя")]
    if c.contract_id:
        parts.append(f"№ {contracts.get(c.contract_id, '')}")
    return " · ".join(parts)[:255]


def make_rule(organization_id: int, c: RuleCandidate, name: str, post: bool) -> RoutineRule:
    """Правило по проводкам последнего месяца с начислением; действует с месяца после него."""
    return RoutineRule(organization_id=organization_id, name=name, legal_entity_id=c.legal_entity_id, day=c.day,
                       valid_from=c.valid_from, post=post,
                       template={"article_id": c.article_id, "description": f"{name} за месяц",
                                 "postings": [posting_template(p) for p in c.last_postings]})


def payment_article(db: Session, organization_id: int, c: PaymentCandidate, rent: set[int]) -> int | None:
    """Статья ДДС платежа: самая частая в оплатах, иначе статья аренды, которая и ДДС выплат."""
    def ok(article_id: int) -> bool:
        a = db.get(Article, article_id)
        return (a is not None and a.organization_id == organization_id and a.is_cash_flow
                and a.cash_flow_direction == "outflow" and not is_group(db, a.id))
    for article_id, _ in c.articles.most_common():
        if ok(article_id):
            return article_id
    return next((a for a in sorted(rent) if ok(a)), None)
