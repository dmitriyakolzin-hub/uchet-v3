"""График кредита или лизинга → периодические платежи платёжного календаря (docs/TZ.md, раздел 36, «Детали 33.2»).

«В платёжный календарь»: дата первого платежа (месяц, с которого создаются заявки), число списания и постоянные суммы
(ответ владельца «1 б»), подставленные из графика. Кредит — два платежа по своим статьям ДДС (тело долга и проценты),
лизинг — один. Платёж действует по месяц последней строки графика с этой суммой; изменился график — срок пересчитывается
(«4 а»). Заявки создаёт и согласует обычный порядок периодических платежей (`periodic.ensure`, финансовый директор).
"""

import calendar
import datetime as dt
from dataclasses import dataclass
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import BankAccount, Cfo, Contract, ContractPayment, DebtSchedule, Executor, PaymentRequest, User
from app.services import periodic

ZERO = Decimal("0")
PART_TITLES = {"principal": "основной долг", "interest": "проценты", "payment": "лизинговый платёж"}


class DebtCalendarError(ValueError):
    """Перенести график в календарь нельзя; текст — для пользователя."""


@dataclass
class Defaults:
    first_date: dt.date | None
    day: int | None
    amounts: dict[str, Decimal]


def parts_of(s: DebtSchedule) -> list[str]:
    return ["payment"] if s.kind == "leasing" else ["principal", "interest"]


def _line_amount(s: DebtSchedule, line, part: str) -> Decimal:
    if part == "payment":
        return line.principal + line.interest
    return getattr(line, part)


def _article(s: DebtSchedule, part: str) -> int | None:
    if part == "interest":
        return s.interest_article_id
    return s.principal_article_id  # погашение / лизинговый платёж


def _month_end(day: dt.date) -> dt.date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def defaults(s: DebtSchedule, today: dt.date | None = None) -> Defaults:
    """Подсказка для окна: ближайшая строка графика с платежом не раньше сегодня (или последняя)."""
    today = today or dt.date.today()
    paying = [ln for ln in s.lines if ln.principal or ln.interest]
    if not paying:
        return Defaults(None, None, {p: ZERO for p in parts_of(s)})
    line = next((ln for ln in paying if ln.pay_date >= today), paying[-1])
    return Defaults(line.pay_date, line.pay_date.day, {p: _line_amount(s, line, p) for p in parts_of(s)})


def terms_of(db: Session, schedule_id: int) -> list[ContractPayment]:
    return list(db.scalars(select(ContractPayment).where(ContractPayment.debt_schedule_id == schedule_id)
                           .order_by(ContractPayment.valid_from, ContractPayment.id)))


def _last_month(s: DebtSchedule, part: str) -> dt.date | None:
    dates = [ln.pay_date for ln in s.lines if _line_amount(s, ln, part)]
    return _month_end(max(dates)) if dates else None


def _settled_months(db: Session, terms: ContractPayment) -> list[dt.date]:
    return list(db.scalars(select(PaymentRequest.period).where(PaymentRequest.periodic_id == terms.id,
                                                               PaymentRequest.status.in_(("approved", "paid")))))


def _drop(db: Session, terms: ContractPayment, from_month: dt.date | None = None) -> None:
    """Убрать условия: неутверждённые заявки удаляются; если есть согласованные или оплаченные — условия закрываются
    месяцем последней из них (и не раньше from_month − 1 день), иначе удаляются."""
    for req in db.scalars(select(PaymentRequest).where(PaymentRequest.periodic_id == terms.id,
                                                       PaymentRequest.status.not_in(("approved", "paid")))):
        db.delete(req)
    settled = _settled_months(db, terms)
    if not settled:
        db.delete(terms)
        return
    end = _month_end(max(settled))
    if from_month is not None and end >= from_month:
        raise DebtCalendarError(
            f"По «{terms.name}» уже есть согласованная или оплаченная заявка за {max(settled):%m.%Y} — "
            "первый платёж должен быть позже")
    terms.valid_to = end


def to_calendar(db: Session, s: DebtSchedule, first_date: dt.date, day: int, amounts: dict[str, Decimal],
                bank_account_id: int | None, cfo_id: int | None, executor_id: int | None, user: User,
                today: dt.date | None = None) -> list[ContractPayment]:
    """Создать (или заменить) периодические платежи графика. Возвращает новые условия."""
    if not s.is_active:
        raise DebtCalendarError("График в архиве — перенести в календарь нельзя")
    if s.contract_id and db.get(Contract, s.contract_id, with_for_update=True).lease_monthly is not None:
        raise DebtCalendarError("Платежи этого договора уже формируются в разделе «Имущество → Лизинг»")
    if not 1 <= day <= 31:
        raise DebtCalendarError("Число списания — от 1 до 31")
    org = s.organization_id
    if bank_account_id is not None:
        account = db.get(BankAccount, bank_account_id)
        if account is None or account.organization_id != org:
            raise DebtCalendarError("Расчётный счёт не найден")
        if account.legal_entity_id != s.legal_entity_id:
            raise DebtCalendarError("Расчётный счёт другого юрлица — выберите счёт юрлица графика")
    for model, value, title in ((Cfo, cfo_id, "ЦФО"), (Executor, executor_id, "ЦФУ")):
        if value is not None:
            obj = db.get(model, value)
            if obj is None or obj.organization_id != org:
                raise DebtCalendarError(f"{title} не найден")
    start = first_date.replace(day=1)
    plans = []
    for part in parts_of(s):
        amount = amounts.get(part) or ZERO
        if amount < 0:
            raise DebtCalendarError("Сумма платежа не может быть отрицательной")
        if not amount:
            continue
        title = PART_TITLES[part]
        article_id = _article(s, part)
        if article_id is None:
            what = "процентов" if part == "interest" else ("лизингового платежа" if part == "payment" else "погашения")
            raise DebtCalendarError(f"Выберите в карточке графика статью ДДС {what}")
        end = _last_month(s, part)
        if end is None or end < start:
            raise DebtCalendarError(f"После {start:%m.%Y} в графике нет платежей «{title}» — проверьте дату первого платежа")
        plans.append((part, amount, article_id, end))
    if not plans:
        raise DebtCalendarError("Укажите сумму платежа")

    for old in terms_of(db, s.id):
        _drop(db, old, start)
    db.flush()
    created = []
    for part, amount, article_id, end in plans:
        terms = ContractPayment(
            organization_id=org, contract_id=None, legal_entity_id=s.legal_entity_id, counterparty_id=s.counterparty_id,
            name=f"{s.name}: {PART_TITLES[part]}", frequency="month", valid_from=start, valid_to=end, day=day,
            amount=amount, bank_account_id=bank_account_id, article_id=article_id, cfo_id=cfo_id,
            executor_id=executor_id, description="по графику «Кредиты и лизинг»", created_by=user.id,
            debt_schedule_id=s.id, debt_part=part)
        db.add(terms)
        created.append(terms)
    db.flush()
    periodic.ensure(db, org, today)
    return created


def remove(db: Session, s: DebtSchedule, today: dt.date | None = None) -> None:
    """Убрать график из календаря (согласованные и оплаченные заявки остаются)."""
    for terms in terms_of(db, s.id):
        _drop(db, terms)
    db.flush()
    periodic.ensure(db, s.organization_id, today)


def refresh(db: Session, s: DebtSchedule, today: dt.date | None = None) -> int:
    """График изменился («4 а»): срок платежей — по месяц последней строки с суммой; суммы остаются введёнными.
    График в архиве или без платежей — платежи закрываются. Возвращает число изменённых условий."""
    changed = 0
    for terms in terms_of(db, s.id):
        end = _last_month(s, terms.debt_part) if s.is_active else None
        if end is None or end < terms.valid_from:
            settled = _settled_months(db, terms)
            end = _month_end(max(settled)) if settled else terms.valid_from - dt.timedelta(days=1)
            if end < terms.valid_from:
                for req in db.scalars(select(PaymentRequest).where(PaymentRequest.periodic_id == terms.id,
                                                                   PaymentRequest.status.not_in(("approved", "paid")))):
                    db.delete(req)
                db.delete(terms)
                changed += 1
                continue
        if terms.valid_to != end:
            terms.valid_to = end
            changed += 1
    if changed:
        db.flush()
        periodic.ensure(db, s.organization_id, today)
    return changed
