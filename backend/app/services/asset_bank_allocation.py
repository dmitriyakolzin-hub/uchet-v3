"""Распределение существующего банковского платежа по имущественным заявкам без новых проводок."""
from decimal import Decimal

from sqlalchemy import func, select

from app.models import AssetRequest, Currency, Operation, PaymentRequest
from app.models.asset import AssetRequestPaymentPlan
from app.services import approval, asset_payment_plan, asset_requests as assets, payment_requests, reports
from app.services.ledger import select_lines


def bank_payment(db, org_id, number, lock=False):
    query = select(Operation).where(Operation.organization_id == org_id, Operation.number == number,
                                    Operation.budget_version_id.is_(None))
    op = db.scalar(query.with_for_update() if lock else query)
    if op is None or op.status != "posted":
        raise assets.AssetRequestError("Укажите номер проведённой банковской операции этой организации")
    query = select_lines(org_id, account_ids=reports.money_account_ids(db)).subquery()
    money = list(db.execute(select(query).where(query.c.operation_id == op.id, query.c.bank_account.is_not(None))).mappings())
    rub = db.scalar(select(Currency.id).where(Currency.code == "RUB"))
    if not money or any(x["currency_id"] != rub for x in money):
        raise assets.AssetRequestError("Нужен исходящий банковский платёж в рублях")
    amount = sum((x["amount_rub"] if x["side"] == "credit" else -x["amount_rub"] for x in money), Decimal(0))
    if amount <= 0:
        raise assets.AssetRequestError("Это не исходящий банковский платёж")
    all_lines = select_lines(org_id).subquery()
    refs = list(db.execute(select(all_lines).where(all_lines.c.operation_id == op.id)).mappings())
    counterparties = {x["counterparty"] for x in refs if x["counterparty"]}
    projects = {x["investment_project_id"] for x in refs if x["investment_project_id"]}
    if len(counterparties) != 1 or len(projects) > 1:
        raise assets.AssetRequestError("Для распределения у платежа должен быть один поставщик и не более одного инвестпроекта")
    used = db.scalar(select(func.coalesce(func.sum(PaymentRequest.amount), 0)).where(
        PaymentRequest.operation_id == op.id, PaymentRequest.status == "paid", PaymentRequest.direction == "out"))
    return op, amount, used, counterparties, projects, {x["bank_account"] for x in money}


def allocate(db, org_id, user, number, parts):
    op, amount, used, cps, projects, banks = bank_payment(db, org_id, number, lock=True)
    ids = [x["plan_id"] for x in parts]
    if len(set(ids)) != len(ids):
        raise assets.AssetRequestError("Одна строка графика указана несколько раз")
    plans = list(db.scalars(select(AssetRequestPaymentPlan).join(AssetRequest)
        .where(AssetRequest.organization_id == org_id, AssetRequestPaymentPlan.id.in_(ids))))
    if len(plans) != len(ids):
        raise assets.AssetRequestError("Строка графика не найдена в этой организации")
    requests = {r.id:r for r in db.scalars(select(AssetRequest).where(AssetRequest.id.in_([p.request_id for p in plans]))
        .order_by(AssetRequest.id).with_for_update().execution_options(populate_existing=True))}
    plans = {p.id:p for p in db.scalars(select(AssetRequestPaymentPlan).where(AssetRequestPaymentPlan.id.in_(ids))
        .order_by(AssetRequestPaymentPlan.id).with_for_update().execution_options(populate_existing=True))}
    if set(plans) != set(ids) or any(p.request_id not in requests for p in plans.values()):
        raise assets.AssetRequestError("График изменился — обновите список и повторите распределение")
    payments = {p.id:p for p in db.scalars(select(PaymentRequest)
        .where(PaymentRequest.id.in_([p.payment_request_id for p in plans.values() if p.payment_request_id]))
        .order_by(PaymentRequest.id).with_for_update().execution_options(populate_existing=True))}
    requested = sum((x["amount"] for x in parts), Decimal(0))
    if requested > amount - used:
        raise assets.AssetRequestError("Распределение превышает нераспределённый остаток банковского платежа")
    target_projects = {requests[p.request_id].project_id for p in plans.values()}
    if len(target_projects) != 1 or projects and target_projects != projects:
        raise assets.AssetRequestError("Общий платёж можно связать с заявками одного инвестпроекта; для разных проектов сначала разнесите банковскую операцию")
    result = []
    for item in parts:
        plan = plans[item["plan_id"]]
        req = requests[plan.request_id]
        pay = payments.get(plan.payment_request_id)
        if pay is None or pay.status != "approved" or pay.direction != "out" or pay.amount != plan.amount:
            raise assets.AssetRequestError("Для распределения нужна согласованная неоплаченная строка графика")
        if pay.legal_entity_id != op.legal_entity_id or pay.counterparty_id not in cps or (
                pay.bank_account_id is not None and pay.bank_account_id not in banks):
            raise assets.AssetRequestError("Юрлицо, поставщик или расчётный счёт не совпадает с банковским платежом")
        if item["amount"] > plan.amount:
            raise assets.AssetRequestError("Сумма превышает остаток выбранной строки графика")
        if item["amount"] < plan.amount:
            if pay.sent_at is not None:
                raise assets.AssetRequestError("Отправленную в банк заявку нельзя разбить на части")
            plan.amount -= item["amount"]
            pay.amount = plan.amount
            paid_part = AssetRequestPaymentPlan(request_id=req.id, pay_date=plan.pay_date, amount=item["amount"],
                                                comment=f"Часть общего платежа № {number}")
            db.add(paid_part); db.flush()
            assets.create_payments(db, req, user)
            db.flush()
            source_pay = pay
            pay = db.get(PaymentRequest, paid_part.payment_request_id)
            # В календаре могли уточнить счёт / статью исходной оплаты — часть наследует именно их.
            for field in ("bank_account_id", "cash_cfo_id", "article_id", "cfo_id", "executor_id", "project_id",
                          "legal_entity_id", "counterparty_id", "contract_id", "description"):
                setattr(pay, field, getattr(source_pay, field))
            approval.event(db, payments[plan.payment_request_id], user, "amount", "Выделена оплаченная часть общего платежа")
        payment_requests.mark_paid(db, pay, op.op_date, op.id, confirmed=op.import_key is not None)
        approval.event(db, pay, user, "paid", f"Распределено из общего платежа, операция № {number}")
        assets.event(db, req, user, "payment_allocated", f"Операция № {number}: {item['amount']} ₽")
        result.append({"request_id":req.id,"payment_request_id":pay.id,"amount":str(item["amount"])})
    db.flush()
    return {"operation_number":number,"allocated":str(requested),"remaining":str(amount-used-requested),"parts":result}
