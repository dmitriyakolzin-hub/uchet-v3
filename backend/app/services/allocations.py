"""Распределения в закрытии периода (docs/TZ.md, раздел 35, «Детали 27.3»).

Правило раскладывает сумму по ЦФО пропорционально базе — обороту за месяц по статьям ОПиУ (с подстатьями):
  share   — введённую сумму (страховые взносы, комиссия эквайринга) по долям базы;
  percent — процент от базы каждого ЦФО (фонд отпускных = ФОТ × 6,6667 %).
База — тот же отбор проводок, что у отчётов (select_lines), без ввода остатков и без закрытия месяца (корр. 84, 90,
91, 99). Расход — дебет − кредит, доход — кредит − дебет. Проводка: дебет — счёт базы (20/26/44 у ФОТ) или счёт
из правила, кредит — счёт правила; ЦФО и статья — там, где они ведутся на счёте.
Выполнение — проведённая операция последним днём месяца по юрлицу (по 100 проводок); повтор заменяет прежнее.
"""

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from app.core.analytics import EMPTY_ALLOWED
from app.models import Account, AllocationRule, AllocationRun, Article, Operation, User
from app.schemas.journal import AnalyticsIn, OperationIn, PostingIn
from app.services import journal
from app.services.articles import is_group, subtree_ids
from app.services.ledger import select_lines
from app.services.plan_methods import split
from app.services.result import MONTHS_GENITIVE, month_end

CENT = Decimal("0.01")
ZERO = Decimal("0")
INCOME_SECTIONS = ("revenue", "other_income")
CLOSING_ACCOUNTS = ("84", "90", "91", "99")
MAX_POSTINGS = 100
FILLED = {"cfo", "pl_item", "counterparty"}  # аналитика, которую распределение заполняет само


class AllocationError(ValueError):
    """Распределить нельзя; текст — для пользователя."""


@dataclass
class Part:
    cfo_id: int | None
    account_id: int  # счёт дебета проводки
    base: Decimal
    amount: Decimal


def _ids(db: Session, codes) -> list[int]:
    return list(db.scalars(select(Account.id).where(Account.code.in_(codes))))


def _month(year: int, month: int) -> tuple[dt.date, dt.date]:
    return dt.date(year, month, 1), month_end(year, month)


def validate(db: Session, rule: AllocationRule) -> None:
    """Проверка правила перед сохранением."""
    if not rule.base_article_ids:
        raise AllocationError("Укажите статьи базы распределения")
    for article_id in rule.base_article_ids:
        article = db.get(Article, article_id)
        if article is None or article.organization_id != rule.organization_id:
            raise AllocationError("Статья базы не найдена в этой организации")
        if not article.is_pl:
            raise AllocationError(f"«{article.name}» — не статья ОПиУ: база считается по статьям ОПиУ")
    article = db.get(Article, rule.article_id)
    if article is None or article.organization_id != rule.organization_id:
        raise AllocationError("Статья проводки не найдена в этой организации")
    if not article.is_pl:
        raise AllocationError(f"«{article.name}» — не статья ОПиУ")
    if is_group(db, article.id):
        raise AllocationError(f"У статьи «{article.name}» есть подстатьи — выберите подстатью")
    if rule.method == "percent" and (rule.percent is None or rule.percent <= 0):
        raise AllocationError("Процент должен быть больше нуля")
    accounts = [a for a in (rule.debit_account_id, rule.credit_account_id) if a is not None]
    parents = set(db.scalars(select(Account.parent_id).where(Account.parent_id.is_not(None))))
    for account_id in accounts:
        account = db.get(Account, account_id)
        if account is None or not account.is_active:
            raise AllocationError("Счёт не найден или в архиве")
        if account.id in parents:
            raise AllocationError(f"У счёта {account.code} есть субсчета — выберите субсчёт")
    credit = db.get(Account, rule.credit_account_id)
    kinds = {a.kind for a in credit.analytics}
    if "counterparty" in kinds and rule.credit_counterparty_id is None:
        raise AllocationError(f"На счёте {credit.code} ведётся контрагент — укажите его в правиле")
    if "counterparty" not in kinds:
        rule.credit_counterparty_id = None


def base(db: Session, rule: AllocationRule, legal_entity_id: int, year: int, month: int
         ) -> dict[tuple[int | None, int], Decimal]:
    """База по (ЦФО, счёт строки базы) за месяц; только положительные значения."""
    start, end = _month(year, month)
    article_ids = sorted({x for a in rule.base_article_ids for x in subtree_ids(db, a)})
    lines = select_lines(rule.organization_id, date_from=start, date_to=end, legal_entity_id=legal_entity_id,
                         opening=False, analytics_in={"pl_item": article_ids},
                         exclude_corr_account_ids=_ids(db, CLOSING_ACCOUNTS)).subquery()
    first = db.get(Article, rule.base_article_ids[0])
    income = first.pl_section in INCOME_SECTIONS
    signed = case((lines.c.side == ("credit" if income else "debit"), lines.c.amount_rub), else_=-lines.c.amount_rub)
    result: dict[tuple[int | None, int], Decimal] = defaultdict(Decimal)
    for cfo_id, account_id, value in db.execute(
            select(lines.c.cfo, lines.c.account_id, func.sum(signed)).group_by(lines.c.cfo, lines.c.account_id)):
        key = (cfo_id, account_id if rule.debit_account_id is None else rule.debit_account_id)
        result[key] += Decimal(value)
    return {k: v for k, v in result.items() if v > 0}


def preview(db: Session, rule: AllocationRule, legal_entity_id: int, year: int, month: int,
            total: Decimal | None = None) -> list[Part]:
    """Раскладка: share — введённая сумма по долям базы; percent — процент от базы каждого ЦФО."""
    found = base(db, rule, legal_entity_id, year, month)
    if rule.method == "share":
        if total is None or total <= 0:
            return [Part(cfo, account, value, ZERO) for (cfo, account), value in found.items()]
        if not found:
            raise AllocationError("База распределения за этот месяц пустая — сумму не на что разложить")
        keys = list(found)
        parts = split(total.quantize(CENT, ROUND_HALF_UP), {i: found[k] for i, k in enumerate(keys)})
        return [Part(k[0], k[1], found[k], parts.get(i, ZERO)) for i, k in enumerate(keys)]
    percent = rule.percent or ZERO
    return [Part(cfo, account, value, (value * percent / 100).quantize(CENT, ROUND_HALF_UP))
            for (cfo, account), value in found.items()]


def _analytics(db: Session, account: Account, rule: AllocationRule, cfo_id: int | None) -> AnalyticsIn:
    kinds = {a.kind for a in account.analytics}
    missing = kinds - FILLED - EMPTY_ALLOWED
    if missing:
        raise AllocationError(f"На счёте {account.code} ведётся аналитика, которую распределение не заполняет: "
                              + ", ".join(sorted(missing)))
    return AnalyticsIn(cfo=cfo_id if "cfo" in kinds else None,
                       pl_item=rule.article_id if "pl_item" in kinds else None,
                       counterparty=rule.credit_counterparty_id if "counterparty" in kinds else None)


def runs(db: Session, rule_id: int, legal_entity_id: int, year: int, month: int) -> list[AllocationRun]:
    return list(db.scalars(select(AllocationRun).where(
        AllocationRun.rule_id == rule_id, AllocationRun.legal_entity_id == legal_entity_id,
        AllocationRun.year == year, AllocationRun.month == month).order_by(AllocationRun.part)))


def undo(db: Session, rule: AllocationRule, legal_entity_id: int, year: int, month: int) -> int:
    """Удалить операции распределения за месяц (закрытый период не даст — before_flush)."""
    found = runs(db, rule.id, legal_entity_id, year, month)
    for run in found:
        op = db.get(Operation, run.operation_id)
        db.delete(run)
        if op is not None:
            db.delete(op)
    db.flush()
    return len(found)


def execute(db: Session, rule: AllocationRule, legal_entity_id: int, year: int, month: int, user: User,
            total: Decimal | None = None) -> list[Operation]:
    """Распределить за месяц: прежнее распределение этого правила по юрлицу заменяется."""
    if rule.method == "share" and (total is None or total <= 0):
        raise AllocationError("Введите сумму, которую нужно распределить")
    parts = [p for p in preview(db, rule, legal_entity_id, year, month, total) if p.amount > 0]
    if not parts:
        raise AllocationError("База распределения за этот месяц пустая — распределять нечего")
    undo(db, rule, legal_entity_id, year, month)
    credit = db.get(Account, rule.credit_account_id)
    accounts = {a.id: a for a in db.scalars(select(Account).where(Account.id.in_({p.account_id for p in parts})))}
    postings = []
    for p in sorted(parts, key=lambda x: (accounts[x.account_id].code, x.cfo_id or 0)):
        postings.append(PostingIn(debit_account_id=p.account_id, credit_account_id=credit.id, amount=p.amount,
                                  debit=_analytics(db, accounts[p.account_id], rule, p.cfo_id),
                                  credit=_analytics(db, credit, rule, p.cfo_id)))
    description = f"{rule.name}, {MONTHS_GENITIVE[month - 1]} {year}" + (
        f": {rule.percent.normalize():f} % от базы" if rule.method == "percent" else ": по доле базы ЦФО")
    created = []
    for part_no, start in enumerate(range(0, len(postings), MAX_POSTINGS)):
        chunk = postings[start:start + MAX_POSTINGS]
        body = OperationIn(legal_entity_id=legal_entity_id, op_date=month_end(year, month), article_id=rule.article_id,
                           description=description, postings=chunk)
        try:
            op = journal.create_posted(db, rule.organization_id, body, user)
        except journal.JournalError as exc:
            raise AllocationError(str(exc)) from None
        db.add(AllocationRun(rule_id=rule.id, legal_entity_id=legal_entity_id, year=year, month=month, part=part_no,
                             amount=sum((x.amount for x in chunk), ZERO), operation_id=op.id, created_by=user.id))
        created.append(op)
    db.flush()
    return created
