"""Плановые оплаты: отдельная сумма на каждую дату, с сохранением проведённых оплат."""
from decimal import Decimal

from sqlalchemy import select

from app.models import AssetRequest, PaymentRequest
from app.models.asset import AssetRequestPaymentPlan
from app.services import approval
from app.services.asset_requests import AssetRequestError, total


def rows(db, req):
    return list(db.scalars(select(AssetRequestPaymentPlan).where(AssetRequestPaymentPlan.request_id == req.id)
                           .order_by(AssetRequestPaymentPlan.pay_date, AssetRequestPaymentPlan.id)))


def view(db, req):
    plans = rows(db, req)
    payments = {p.id:p for p in db.scalars(select(PaymentRequest).where(
        PaymentRequest.id.in_([p.payment_request_id for p in plans if p.payment_request_id])))}
    return [{"id":p.id,"pay_date":p.pay_date,"amount":str(p.amount),"comment":p.comment,
             "payment_request_id":p.payment_request_id,"status":payments[p.payment_request_id].status if p.payment_request_id in payments else None,
             "paid_on":payments[p.payment_request_id].paid_on if p.payment_request_id in payments else None,
             "locked":p.payment_request_id in payments and (payments[p.payment_request_id].status == "paid"
                        or payments[p.payment_request_id].sent_at is not None)} for p in plans]


def sync_payment(db, pay):
    plan = db.scalar(select(AssetRequestPaymentPlan).where(AssetRequestPaymentPlan.payment_request_id == pay.id))
    if plan is None:
        return
    if pay.amount != plan.amount:
        from app.services.payment_requests import RequestError
        raise RequestError("Суммы оплаты имущества меняются в графике исходной заявки")
    plan.pay_date = pay.pay_date
    db.flush()
    req = db.get(AssetRequest, plan.request_id)
    req.pay_date = min(p.pay_date for p in rows(db, req))


def save(db, req, data, user):
    previous = rows(db, req)
    if data is None:
        if req.purchase_kind == "leasing":
            data = []
        elif previous:
            data = [{"id":p.id,"pay_date":p.pay_date,"amount":p.amount,"comment":p.comment} for p in previous]
        else:
            data = [{"pay_date": req.pay_date, "amount": total(req), "comment": ""}]
    if req.purchase_kind == "leasing":
        if data:
            raise AssetRequestError("График лизинга задаётся платежом и сроком договора")
    elif not data or sum((x["amount"] for x in data), Decimal(0)) != total(req):
        raise AssetRequestError("Сумма графика должна точно совпадать со стоимостью заявки")
    existing = {p.id: p for p in previous}
    submitted = [x["id"] for x in data if x.get("id") is not None]
    if len(set(submitted)) != len(submitted) or any(x not in existing for x in submitted):
        raise AssetRequestError("Строка графика не найдена в этой заявке или указана повторно")
    pay_ids = [p.payment_request_id for p in previous if p.payment_request_id]
    payments = {p.id: p for p in db.scalars(select(PaymentRequest).where(PaymentRequest.id.in_(pay_ids))
        .order_by(PaymentRequest.id).with_for_update().execution_options(populate_existing=True))}
    result = []
    for item in data:
        plan = existing.get(item.get("id"))
        if plan is None:
            plan = AssetRequestPaymentPlan(request_id=req.id)
            db.add(plan)
        pay = payments.get(plan.payment_request_id)
        if pay and (pay.status == "paid" or pay.sent_at is not None):
            if (pay.pay_date, pay.amount) != (item["pay_date"], item["amount"]):
                raise AssetRequestError("Оплаченную или отправленную в банк строку графика менять нельзя")
        elif pay:
            if pay.status != "approved":
                raise AssetRequestError("Связанная оплата должна быть согласована")
            if (pay.pay_date, pay.amount) != (item["pay_date"], item["amount"]):
                approval.event(db, pay, user, "edited", "План оплаты уточнён в заявке на имущество")
            pay.pay_date, pay.amount = item["pay_date"], item["amount"]
        plan.pay_date, plan.amount, plan.comment = item["pay_date"], item["amount"], item.get("comment", "")
        result.append(plan)
    retained = {p.id for p in result if p.id is not None}
    for plan in previous:
        if plan.id in retained:
            continue
        pay = payments.get(plan.payment_request_id)
        if pay and (pay.status == "paid" or pay.sent_at is not None):
            raise AssetRequestError("Оплаченную или отправленную в банк строку графика удалять нельзя")
        if pay:
            db.delete(pay)
        db.delete(plan)
    if data:
        req.pay_date = min(x["pay_date"] for x in data)
    db.flush()
    return result
