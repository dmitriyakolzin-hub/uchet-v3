"""Единый график договора. Заявки делят стоимость, не увеличивая сумму обязательства."""
from decimal import Decimal

from sqlalchemy import func, select

from app.models import AssetRequest, ContractPayment, DebtSchedule, PaymentRequest, PaymentRequestFile
from app.services import approval, asset_requests as assets, asset_route, leasing, payment_requests, periodic
from app.services.leasing import LeasingError, ZERO

PARTS = {"advance": "Первоначальный взнос", "buyout": "Выкупная стоимость"}


def total(c):
    return c.lease_monthly * c.lease_months + c.lease_advance + c.lease_buyout


def split(amount, weights):
    """Метод наибольших остатков. При равных остатках приоритет у меньшего ID заявки."""
    cents = int(amount * 100)
    scale = sum(weights)
    parts = [divmod(cents * weight, scale) for weight in weights]
    order = sorted(range(len(parts)), key=lambda i: -parts[i][1])
    extra = set(order[:cents - sum(q for q, _ in parts)])
    return [Decimal(q + int(i in extra)).scaleb(-2) for i, (q, _) in enumerate(parts)]


def members(db, c, terms):
    query = select(AssetRequest).where(AssetRequest.periodic_id == terms.id)
    rows = list(db.scalars(query.order_by(AssetRequest.id).with_for_update(skip_locked=True)))
    if len(rows) != db.scalar(query.with_only_columns(func.count(AssetRequest.id))):
        raise LeasingError("Заявки договора сейчас изменяются. Обновите страницу и повторите")
    if any(r.organization_id != c.organization_id or r.contract_id != c.id or r.purchase_kind != "leasing"
           or r.legal_entity_id != c.legal_entity_id or r.counterparty_id != c.counterparty_id for r in rows):
        raise LeasingError("Проверьте стороны договора и привязку заявок к графику")
    return rows


def basis(r):
    return r.price or r.lease_basis_price


def allocate(db, c, rows, user, reason):
    for r in rows:
        if not basis(r) or basis(r) <= 0 or r.quantity <= 0:
            raise LeasingError(f"В заявке № {r.number} нет цены или количества для распределения лизинга")
    weights = [int(basis(r) * 100) * r.quantity for r in rows]
    shares = split(total(c), weights)
    monthly = split(c.lease_monthly, weights)
    for r, share, payment in zip(rows, shares, monthly):
        r.lease_total_share, r.lease_payment = share, payment
        r.pay_date, r.lease_months = c.lease_first_on, c.lease_months
        for item in leasing.request_items(db, r):
            item.lease_contract_id, item.upgraded_price = c.id, leasing.upgraded_price(r)
        assets.event(db, r, user, "lease_edited",
                     f"{reason}. Договор № {c.number}, {c.lease_months} мес. с {c.lease_first_on:%d.%m.%Y}, "
                     f"взнос {c.lease_advance} ₽, платёж {c.lease_monthly} ₽, выкуп {c.lease_buyout} ₽. "
                     f"Распределение по цене {basis(r)} ₽ × {r.quantity} шт. Доля заявки {share} ₽")
    db.flush()
    for r in rows:
        if r.needed_on:
            asset_route.recompute(db, r)


def can_remove(db, p):
    return (periodic.editable_payment(p)
            and not db.scalar(select(PaymentRequestFile.id).where(PaymentRequestFile.request_id == p.id).limit(1))
            and not db.scalar(select(PaymentRequest.id).where(PaymentRequest.linked_id == p.id).limit(1)))


def extra_payments(db, c, terms, rows, user, changed):
    existing = {p.lease_part: p for p in db.scalars(select(PaymentRequest).where(
        PaymentRequest.contract_id == c.id, PaymentRequest.lease_part.is_not(None)).with_for_update())}
    projects = {r.project_id for r in rows if r.project_id and r.cost_kind == "invest"}
    project = next(iter(projects)) if len(projects) == 1 else c.project_id
    for part, label in PARTS.items():
        amount = getattr(c, "lease_" + part)
        day = getattr(c, "lease_" + part + "_on")
        pay = existing.get(part)
        if pay and part not in changed:
            if periodic.editable_payment(pay):
                pay.project_id = project
            continue
        if not amount:
            if pay:
                if not can_remove(db, pay):
                    raise LeasingError(f"{label}. Нельзя удалить защищённый платёж № {pay.number}")
                db.delete(pay)
            continue
        if pay:
            if (pay.pay_date, pay.amount) == (day, amount):
                continue
            if not periodic.editable_payment(pay):
                raise LeasingError(f"{label}. Платёж № {pay.number} уже зафиксирован в календаре")
            pay.pay_date, pay.amount = day, amount
            approval.event(db, pay, user, "edited", "Изменены общие условия лизинга")
            continue
        duplicate = db.scalar(select(PaymentRequest.number).where(PaymentRequest.contract_id == c.id,
            PaymentRequest.lease_part.is_(None), PaymentRequest.periodic_id.is_(None),
            PaymentRequest.direction == "out", PaymentRequest.pay_date == day, PaymentRequest.amount == amount,
            PaymentRequest.status != "rejected").limit(1))
        if duplicate:
            raise LeasingError(f"{label}. Проверьте возможный повтор платежа № {duplicate} по договору")
        pay = PaymentRequest(organization_id=c.organization_id, contract_id=c.id, lease_part=part,
            number=payment_requests.next_number(db, c.organization_id), pay_date=day, amount=amount,
            legal_entity_id=c.legal_entity_id, counterparty_id=c.counterparty_id, article_id=terms.article_id,
            bank_account_id=terms.bank_account_id, cfo_id=terms.cfo_id, project_id=project, direction="out",
            source="asset", status="draft", initiator="finance", created_by=user.id,
            description=f"{label} по договору лизинга № {c.number}")
        db.add(pay)
        db.flush()
        approval.event(db, pay, user, "created", pay.description)
        approval.submit(db, pay, user)


def end_date(c):
    try:
        return periodic._month_end(periodic._shift(c.lease_first_on, c.lease_months - 1))
    except (ValueError, OverflowError):
        raise LeasingError("Проверьте дату окончания лизинга") from None


def configure(db, c, user, data, confirmed_count, basis_prices):
    if c.kind != "leasing" or not c.is_active:
        raise LeasingError("Выберите действующий договор лизинга")
    if db.scalar(select(ContractPayment.id).join(DebtSchedule, DebtSchedule.id == ContractPayment.debt_schedule_id)
                 .where(DebtSchedule.contract_id == c.id).limit(1)):
        raise LeasingError("У договора уже есть платежи в календаре из графика кредитов и лизинга")
    schedules = list(db.scalars(select(ContractPayment).where(ContractPayment.contract_id == c.id).with_for_update()))
    if len(schedules) > 1:
        raise LeasingError("У договора несколько графиков. Проверьте периодические платежи")
    terms = schedules[0] if schedules else None
    rows = members(db, c, terms) if terms else []
    if terms and (not rows or terms.organization_id != c.organization_id or terms.frequency != "month"
                  or terms.debt_schedule_id is not None):
        raise LeasingError("У договора уже есть отдельный график. Проверьте периодические платежи")
    if confirmed_count != len(rows):
        raise LeasingError(f"Подтвердите изменение условий для всех заявок договора ({len(rows)})")
    if set(basis_prices) - {r.id for r in rows if not r.price}:
        raise LeasingError("Цену для распределения можно указать только для позиций этого договора без цены покупки")
    for r in rows:
        if r.id in basis_prices:
            r.lease_basis_price = basis_prices[r.id]
    changed = {part for part in PARTS if any(getattr(c, name) != data[name]
               for name in ("lease_" + part, "lease_" + part + "_on"))}
    reason = "Изменены общие условия" if c.lease_monthly else "Установлены общие условия"
    for name, value in data.items():
        setattr(c, name, value)
    end = end_date(c)
    if total(c) >= Decimal("1e16"):
        raise LeasingError("Стоимость договора превышает допустимую сумму")
    if not terms:
        return  # Фактический график возникает при первом согласовании юристом.
    paid = ZERO
    for p in db.scalars(select(PaymentRequest).where(leasing.payment_filter(terms)).with_for_update()):
        if p.status == "paid":
            paid += p.amount
        if p.lease_part:
            continue
        if p.source != "periodic" or not p.period or p.organization_id != c.organization_id:
            raise LeasingError(f"Проверьте привязку платежа № {p.number} к графику")
        if not c.lease_first_on.replace(day=1) <= p.period <= end and not can_remove(db, p):
            raise LeasingError(f"Новый срок исключает защищённый платёж № {p.number} за {p.period:%m.%Y}")
    if total(c) < paid:
        raise LeasingError("Новая сумма договора меньше уже оплаченной")
    terms.amount, terms.valid_from, terms.valid_to = c.lease_monthly, c.lease_first_on, end
    terms.day = c.lease_first_on.day
    sync(db, c, terms, rows, user, reason, changed)


def sync(db, c, terms, rows, user, reason, changed=()):
    terms.description = ("заявки на имущество " + ", ".join(f"№ {r.number}" for r in rows))[:500]
    allocate(db, c, rows, user, reason)
    extra_payments(db, c, terms, rows, user, changed)
    db.flush()
    periodic.ensure(db, c.organization_id, lease=terms)


def detach(db, c, terms, req, user):
    rows = [r for r in members(db, c, terms) if r.id != req.id]
    for item in leasing.request_items(db, req):
        item.lease_contract_id, item.upgraded_price = None, None
    req.periodic_id = req.lease_total_share = req.lease_payment = req.lease_months = req.contract_id = None
    req.pay_date = req.lease_basis_price = None
    db.flush()
    if rows:
        sync(db, c, terms, rows, user, f"Исключена заявка № {req.number}")
        return
    for pay in db.scalars(select(PaymentRequest).where(leasing.payment_filter(terms)).with_for_update()):
        if not can_remove(db, pay):
            raise LeasingError(f"Нельзя убрать последнюю заявку. Защищён платёж № {pay.number}")
        db.delete(pay)
    db.flush()
    db.delete(terms)
    db.flush()
