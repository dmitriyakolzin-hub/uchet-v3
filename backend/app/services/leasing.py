"""Договоры лизинга (docs/TZ.md, раздел 28, «Детали 21.2»).

Решение финансового директора «лизинг» — без поставщика и платежей: заявка ждёт договор. Когда договор подписан,
финансовый директор заполняет лизинг: договор (вид «лизинг») с лизингодателем, платёж по заявке в месяц, срок, первый
платёж. Условия платежа — одни на договор (периодический платёж «Лизинг: договор № …»); если договор уже есть
у другой заявки — срок и даты берутся из него, платёж договора = сумма платежей его заявок. Единицы имущества заявки
получают договор лизинга и цену с удорожанием (платёж заявки × срок / количество).
"""

import datetime as dt
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session

from app.core.money import round_money
from app.models import BankAccount, Contract, ContractPayment, PaymentRequest, PaymentRequestFile, User
from app.models.asset import AssetItem, AssetReceipt, AssetRequest
from app.services import periodic
from app.services.articles import is_group, system_article

ZERO = Decimal("0.00")
MAX_MONTHS = 120


class LeasingError(ValueError):
    pass


def months_of(terms: ContractPayment) -> int:
    end = terms.valid_to or terms.valid_from
    return (end.year * 12 + end.month) - (terms.valid_from.year * 12 + terms.valid_from.month) + 1


def lease_terms(db: Session, contract_id: int) -> ContractPayment | None:
    """Условия платежа договора лизинга (последние)."""
    return db.scalar(select(ContractPayment).where(ContractPayment.contract_id == contract_id)
                     .order_by(ContractPayment.valid_from.desc(), ContractPayment.id.desc()).limit(1))


def pending(req: AssetRequest) -> bool:
    """Решение «лизинг» принято, договор ещё не заполнен."""
    return req.purchase_kind == "leasing" and req.periodic_id is None and req.status not in (
        "draft", "pending", "revision", "rejected", "cancelled")


def request_items(db: Session, req: AssetRequest) -> list[AssetItem]:
    return list(db.scalars(select(AssetItem).join(AssetReceipt, AssetReceipt.id == AssetItem.receipt_id)
                           .where(AssetReceipt.request_id == req.id)))


def upgraded_price(req: AssetRequest) -> Decimal | None:
    if req.lease_total_share is not None:
        return round_money(req.lease_total_share / req.quantity)
    if req.lease_payment is None or not req.lease_months:
        return None
    return round_money(req.lease_payment * req.lease_months / req.quantity)


def payment_filter(terms):
    return or_(PaymentRequest.periodic_id == terms.id, and_(PaymentRequest.contract_id == terms.contract_id,
                                                           PaymentRequest.lease_part.is_not(None)))


def set_lease(db: Session, req: AssetRequest, user: User, *, contract_id: int, payment: Decimal | None,
              months: int | None, first_payment: dt.date | None, bank_account_id: int | None,
              article_id: int | None) -> str:
    """Заполнить лизинг по заявке; возвращает текст для истории."""
    if not pending(req):
        raise LeasingError("Лизинг заполняется после решения финансового директора «лизинг», один раз")
    contract = db.get(Contract, contract_id, with_for_update=True)
    if contract is None or contract.organization_id != req.organization_id:
        raise LeasingError("Договор не найден в этой организации")
    if contract.kind != "leasing":
        raise LeasingError("Выберите договор вида «Лизинг»")
    if req.legal_entity_id is not None and contract.legal_entity_id != req.legal_entity_id:
        raise LeasingError("Договор лизинга — того юрлица, которое покупает по заявке")
    shared = contract.lease_monthly is not None
    if shared:
        if not contract.is_active:
            raise LeasingError("Договор лизинга закрыт")
        payment, months, first_payment = contract.lease_monthly, contract.lease_months, contract.lease_first_on
    if payment is None or payment <= 0:
        raise LeasingError("Укажите ежемесячный платёж по этой заявке")
    terms = lease_terms(db, contract.id)
    if terms is None:
        if not months or not 1 <= months <= MAX_MONTHS:
            raise LeasingError(f"Срок лизинга — от 1 до {MAX_MONTHS} месяцев")
        if first_payment is None:
            raise LeasingError("Укажите дату первого платежа")
        bank = db.get(BankAccount, bank_account_id) if bank_account_id else None
        if bank_account_id and (bank is None or bank.legal_entity_id != contract.legal_entity_id):
            raise LeasingError("Расчётный счёт — юрлица договора")
        if article_id is not None:
            from app.models import Article

            article = db.get(Article, article_id)
            if article is None or article.organization_id != req.organization_id or not article.is_cash_flow \
                    or article.cash_flow_direction != "outflow" or is_group(db, article.id):
                raise LeasingError("Статья — статья ДДС выплат без подстатей")
        else:
            default = system_article(db, req.organization_id, "asset_purchase")
            article_id = default.id if default else None
        last = periodic._shift(first_payment, months - 1)
        terms = ContractPayment(
            organization_id=req.organization_id, legal_entity_id=contract.legal_entity_id,
            counterparty_id=contract.counterparty_id, contract_id=contract.id,
            name=f"Лизинг: договор № {contract.number}"[:255], frequency="month", valid_from=first_payment,
            valid_to=periodic._month_end(last), day=first_payment.day, amount=payment, bank_account_id=bank_account_id,
            article_id=article_id, cfo_id=req.cfo_id, description=f"заявка на имущество № {req.number}",
            created_by=user.id)
        db.add(terms)
        db.flush()
        text = f"новые условия: {_money(payment)} в месяц × {months} мес. с {first_payment:%d.%m.%Y}"
    elif not shared:
        terms.amount = terms.amount + payment
        terms.description = (f"{terms.description}, № {req.number}" if terms.description else
                             f"заявка на имущество № {req.number}")[:500]
        text = f"платёж договора теперь {_money(terms.amount)} в месяц (+{_money(payment)})"
    req.contract_id, req.counterparty_id, req.legal_entity_id = contract.id, contract.counterparty_id, \
        contract.legal_entity_id
    req.lease_payment, req.lease_months, req.pay_date, req.periodic_id = payment, months_of(terms), \
        terms.valid_from, terms.id
    if bank_account_id and req.bank_account_id is None:
        req.bank_account_id = bank_account_id
    if shared:
        from app.services import asset_lease_contracts as common

        db.flush()
        rows = common.members(db, contract, terms)
        common.sync(db, contract, terms, rows, user, f"Добавлена заявка № {req.number}")
        return f"Общие условия договора № {contract.number}, доля заявки {_money(req.lease_total_share)} ₽"
    price = upgraded_price(req)
    for item in request_items(db, req):
        item.lease_contract_id, item.upgraded_price = contract.id, price
    db.flush()
    periodic.ensure(db, req.organization_id)
    return f"договор лизинга № {contract.number}: {text}"


def _members(req: AssetRequest):
    return select(AssetRequest).where(AssetRequest.organization_id == req.organization_id,
                                      AssetRequest.periodic_id == req.periodic_id)


def lease_request_count(db: Session, req: AssetRequest) -> int:
    if req.periodic_id is None:
        return 0
    return db.scalar(_members(req).with_only_columns(func.count(AssetRequest.id)))


def revise_lease(db: Session, req: AssetRequest, user: User, *, lease_payment: Decimal,
                 lease_months: int, pay_date: dt.date, confirmed_lease_count: int = 0) -> None:
    """Исправить существующий график на месте. Срок и первая дата общие, доля платежа индивидуальна."""
    from app.services import asset_requests as assets, asset_route

    if req.lease_total_share is not None:
        raise LeasingError("Измените общие условия в карточке договора на вкладке «Лизинг»")
    if req.purchase_kind != "leasing" or req.periodic_id is None or not req.contract_id or not req.lease_payment:
        raise LeasingError("Сначала оформите договор и график лизинга")
    if not lease_payment or lease_payment <= 0 or not lease_months or not 1 <= lease_months <= MAX_MONTHS or not pay_date:
        raise LeasingError(f"Укажите платёж, срок от 1 до {MAX_MONTHS} месяцев и дату первого платежа")
    dates_changed = (lease_months, pay_date) != (req.lease_months, req.pay_date)
    if not dates_changed and lease_payment == req.lease_payment:
        return
    contract = db.get(Contract, req.contract_id, with_for_update=True)
    if (not contract or contract.organization_id != req.organization_id or contract.kind != "leasing"
            or not contract.is_active):
        raise LeasingError("Проверьте действующий договор лизинга")
    terms = db.get(ContractPayment, req.periodic_id, with_for_update=True)
    if (not terms or terms.organization_id != req.organization_id or terms.contract_id != contract.id
            or terms.frequency != "month" or terms.debt_schedule_id is not None
            or db.scalar(select(ContractPayment.id).where(ContractPayment.contract_id == contract.id,
                                                           ContractPayment.id != terms.id).limit(1))):
        raise LeasingError("Проверьте график договора. Для изменения нужен единый ежемесячный график лизинга")
    # Начальная заявка заблокирована обработчиком. Вторая параллельная правка могла занять соседнюю.
    members = list(db.scalars(_members(req).order_by(AssetRequest.id).with_for_update(skip_locked=True)))
    if len(members) != lease_request_count(db, req):
        raise LeasingError("График сейчас редактируется. Обновите заявку и повторите изменение")
    if dates_changed and len(members) > 1 and confirmed_lease_count != len(members):
        raise LeasingError(f"Подтвердите изменение общего графика для всех заявок договора ({len(members)})")
    if any(r.contract_id != contract.id or r.purchase_kind != "leasing" or not r.lease_payment for r in members):
        raise LeasingError("Проверьте привязку заявок к договору лизинга")
    try:
        end = periodic._month_end(periodic._shift(pay_date, lease_months - 1))
    except (ValueError, OverflowError):
        raise LeasingError("Проверьте дату окончания лизинга") from None
    amount = terms.amount - req.lease_payment + lease_payment
    if not ZERO < amount < Decimal("1e16"):
        raise LeasingError("Проверьте сумму ежемесячного платежа договора")
    payments = list(db.scalars(select(PaymentRequest).where(PaymentRequest.periodic_id == terms.id)
                               .order_by(PaymentRequest.period).with_for_update().execution_options(populate_existing=True)))
    for payment in payments:
        if payment.source != "periodic" or not payment.period or payment.organization_id != req.organization_id:
            raise LeasingError(f"Проверьте привязку платежа № {payment.number} к графику")
        if pay_date.replace(day=1) <= payment.period <= end:
            continue
        if (not periodic.editable_payment(payment)
                or db.scalar(select(PaymentRequestFile.id).where(PaymentRequestFile.request_id == payment.id).limit(1))
                or db.scalar(select(PaymentRequest.id).where(PaymentRequest.linked_id == payment.id).limit(1))):
            raise LeasingError(f"Платёж № {payment.number} за {payment.period:%m.%Y} нельзя исключить. "
                               "Выберите срок и первую дату, включающие этот месяц")
    if amount * lease_months < sum((p.amount for p in payments if p.status == "paid"), ZERO):
        raise LeasingError("Новая сумма договора меньше уже оплаченной")

    terms.amount = amount
    if dates_changed:
        terms.valid_from, terms.valid_to, terms.day = pay_date, end, pay_date.day
    changed = members if dates_changed else [req]
    for member in changed:
        old_date = member.pay_date.strftime("%d.%m.%Y") if member.pay_date else "—"
        before = f"{member.lease_months} мес. с {old_date}, {_money(member.lease_payment)} ₽/мес."
        if member.id == req.id:
            member.lease_payment = lease_payment
        member.lease_months, member.pay_date = lease_months, pay_date
        price = upgraded_price(member)
        if price >= Decimal("1e16"):
            raise LeasingError(f"Слишком большая цена с удорожанием в заявке № {member.number}")
        for item in request_items(db, member):
            item.upgraded_price = price
        assets.event(db, member, user, "lease_edited",
                     f"Договор № {contract.number}, заявка № {req.number}. {before} → "
                     f"{lease_months} мес. с {pay_date:%d.%m.%Y}, {_money(member.lease_payment)} ₽/мес.")
    db.flush()
    for member in changed:
        if member.needed_on:
            asset_route.recompute(db, member)
    periodic.ensure(db, req.organization_id, lease=terms)


def unset_lease(db: Session, req: AssetRequest, user: User | None = None) -> None:
    """Снять сведения о лизинге: доля заявки уходит из платежа договора; последняя заявка договора — условия
    и неоплаченные заявки на оплату удаляются (если по ним уже платили — нельзя)."""
    if req.periodic_id is None:
        return
    if req.lease_total_share is not None:
        from app.services import asset_lease_contracts as common

        contract = db.get(Contract, req.contract_id, with_for_update=True)
        terms = db.get(ContractPayment, req.periodic_id, with_for_update=True)
        return common.detach(db, contract, terms, req, user)
    terms = db.get(ContractPayment, req.periodic_id)
    others = db.scalar(select(func.count(AssetRequest.id)).where(AssetRequest.periodic_id == req.periodic_id,
                                                                 AssetRequest.id != req.id)) or 0
    if terms is not None:
        if others and terms.contract_id is not None:
            terms.amount = terms.amount - (req.lease_payment or ZERO)
            if terms.amount <= 0:
                raise LeasingError("Платёж договора после снятия заявки — не больше нуля; проверьте платежи заявок")
        else:
            payments = list(db.scalars(select(PaymentRequest).where(PaymentRequest.periodic_id == terms.id)))
            if any(p.status == "paid" for p in payments):
                raise LeasingError("По лизингу уже есть оплата — сначала снимите отметку об оплате в календаре")
            for p in payments:
                db.delete(p)
            req.periodic_id = None
            db.flush()
            db.delete(terms)
    req.periodic_id = None
    req.lease_payment, req.lease_months, req.contract_id = None, None, None
    for item in request_items(db, req):
        item.lease_contract_id, item.upgraded_price = None, None
    db.flush()
    periodic.ensure(db, req.organization_id)


def _money(value: Decimal) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


# --- обзор договоров лизинга ---


@dataclass
class ContractView:
    contract: Contract
    terms: ContractPayment | None
    months: int | None
    total: Decimal | None  # платёж × срок
    paid: Decimal
    requests: list[AssetRequest] = field(default_factory=list)
    items: list[AssetItem] = field(default_factory=list)
    payments: list[PaymentRequest] = field(default_factory=list)


def overview(db: Session, organization_id: int) -> list[ContractView]:
    contracts = list(db.scalars(select(Contract).where(Contract.organization_id == organization_id,
                                                       Contract.kind == "leasing")
                                .order_by(Contract.contract_date.desc().nulls_last(), Contract.number)))
    result = []
    for c in contracts:
        terms = lease_terms(db, c.id)
        payments = list(db.scalars(select(PaymentRequest).where(payment_filter(terms))
                                   .order_by(PaymentRequest.pay_date))) if terms else []
        months = months_of(terms) if terms else None
        total = round_money(terms.amount * months) if terms else None
        if c.lease_monthly is not None:
            from app.services import asset_lease_contracts as common

            total, months = common.total(c), c.lease_months
        result.append(ContractView(
            contract=c, terms=terms, months=months, total=total,
            paid=sum((p.amount for p in payments if p.status == "paid"), ZERO),
            requests=list(db.scalars(select(AssetRequest).where(AssetRequest.contract_id == c.id,
                                                                AssetRequest.purchase_kind == "leasing")
                                     .order_by(AssetRequest.number))),
            items=list(db.scalars(select(AssetItem).where(AssetItem.lease_contract_id == c.id)
                                  .order_by(AssetItem.number))),
            payments=payments))
    return result


def remaining_by_item(db: Session, items: list[AssetItem]) -> dict[int, Decimal]:
    """Остаток лизинга единицы с договором: цена с удорожанием × неоплаченная доля договора."""
    result: dict[int, Decimal] = {}
    shares: dict[int, Decimal | None] = {}
    for item in items:
        if item.lease_contract_id is None or item.upgraded_price is None:
            continue
        if item.lease_contract_id not in shares:
            terms = lease_terms(db, item.lease_contract_id)
            share = None
            if terms is not None:
                contract = db.get(Contract, item.lease_contract_id)
                total = terms.amount * months_of(terms) + (contract.lease_advance or ZERO) + (contract.lease_buyout or ZERO)
                paid = db.scalar(select(func.coalesce(func.sum(PaymentRequest.amount), 0)).where(
                    payment_filter(terms), PaymentRequest.status == "paid")) or 0
                share = max(ZERO, (total - Decimal(paid)) / total) if total else None
            shares[item.lease_contract_id] = share
        share = shares[item.lease_contract_id]
        if share is not None:
            result[item.id] = round_money(item.upgraded_price * share)
    return result
