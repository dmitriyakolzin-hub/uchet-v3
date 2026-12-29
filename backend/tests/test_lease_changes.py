"""Исправление графика лизинга из карточки имущества и при повторном решении CFO."""
import datetime as dt
from decimal import Decimal

from sqlalchemy import select

from app.models import (AssetItem, AssetReceipt, AssetRequest, AssetRequestEvent, ContractPayment, PaymentRequest,
                        PaymentRequestFile)
from app.services import periodic
from tests.test_asset_bulk_receipts import controls, document, receive_body  # noqa: F401
from tests.test_asset_procurement import call, financing, procurement, to_finance  # noqa: F401
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401


def order(client, e, contract_id=None, start=None, amount="500"):
    req, _, _ = to_finance(client, e)
    if not contract_id:
        contract_id = e["post"]("contracts", {"counterparty_id": e["cp"]["id"], "legal_entity_id": e["le"].id,
            "currency_id": e["contract"]["currency_id"], "kind": "leasing", "number": "Л-изменение"})["id"]
    lease = dict(lease_payment=amount, lease_months=12, pay_date=(start or dt.date.today().replace(day=12)).isoformat())
    call(client, e, req, "finance", actor="h", **financing_lease(e, lease))
    return call(client, e, req, "legal-approve", actor="lawyer", contract_id=contract_id), lease


def financing_lease(e, lease):
    return {**financing(e), "purchase_kind": "leasing", "funding_source": "Лизинг", **lease}


def schedule(db, req):
    db.expire_all()
    terms = db.get(ContractPayment, db.get(AssetRequest, req["id"]).periodic_id)
    payments = list(db.scalars(select(PaymentRequest).where(PaymentRequest.periodic_id == terms.id)
                               .order_by(PaymentRequest.period)))
    return terms, payments


def test_refinance_with_paid_and_planned(client, controls, db):
    e = controls
    req, lease = order(client, e)
    terms, payments = schedule(db, req)
    original_id = terms.id
    ids = [p.id for p in payments]
    original_day = payments[0].pay_date
    payments[0].status, payments[0].paid_on = "paid", dt.date.today()
    db.commit()
    call(client, e, req, "return", actor="admin", stage="financing", comment="Поправить лизинг")
    start = dt.date.today().replace(day=23)
    data = financing_lease(e, {**lease, "pay_date": start.isoformat(), "lease_months": 2, "lease_payment": "650"})
    call(client, e, req, "finance", actor="h", expected=422, **{**data, "purchase_kind": "prepay"})
    call(client, e, req, "finance", actor="h", expected=422, **{**data, "lease_payment": None})
    result = call(client, e, req, "finance", actor="h", expected_on="2027-03-01", **data)
    assert result["workflow_stage"] == "legal_review" and result["expected_on"] == "2027-03-01"
    again = call(client, e, req, "legal-approve", actor="lawyer", comment="Согласовано")
    assert again["workflow_stage"] == "ordered" and again["lease_months"] == 2
    terms, payments = schedule(db, req)
    assert terms.id == original_id and terms.valid_from == start and terms.amount == Decimal("650")
    assert terms.valid_to == periodic._month_end(periodic._shift(start, 1))
    assert [p.id for p in payments] == ids[:2]
    assert (payments[0].status, payments[0].pay_date, payments[0].amount) == ("paid", original_day, 500)
    assert payments[1].amount == 650 and payments[1].pay_date == periodic.pay_day(payments[1].period, 23)
    call(client, e, req, "planning", actor="h", lease={**lease, "lease_months": 24})
    terms, payments = schedule(db, req)
    assert len(payments) == 3 and payments[0].id == ids[0] and terms.amount == 500


def test_shared_schedule_and_received_batch(client, controls, db):
    e = controls
    req, lease = order(client, e)
    other, _ = order(client, e, req["contract_id"], amount="700")
    receipt = client.post(f"/api/asset-requests/{other['id']}/receive", headers=e["h"],
                          json=receive_body(e, document(client, e, other), quantity=2))
    assert receipt.status_code == 200, receipt.text
    info = client.get(f"/api/asset-requests/{req['id']}/workflow", headers=e["h"]).json()
    assert info["lease_request_count"] == 2
    changes = {**lease, "lease_months": 18, "lease_payment": "550"}
    call(client, e, req, "planning", actor="buyer", expected=403, lease=changes)
    call(client, e, req, "planning", actor="h", expected=422, lease=changes)
    assert schedule(db, req)[0].amount == 1200
    updated = call(client, e, req, "planning", actor="h", lease={**changes, "confirmed_lease_count": 2})
    assert updated["workflow_stage"] == "ordered"
    terms, payments = schedule(db, req)
    assert terms.amount == 1250 and all(p.amount == 1250 for p in payments)
    sibling = db.get(AssetRequest, other["id"])
    assert (sibling.workflow_stage, sibling.lease_months, sibling.lease_payment) == ("received", 18, 700)
    item = db.scalar(select(AssetItem).join(AssetReceipt, AssetReceipt.id == AssetItem.receipt_id)
                     .where(AssetReceipt.request_id == other["id"]))
    assert item.upgraded_price == 6300
    assert db.scalar(select(AssetRequestEvent.id).where(AssetRequestEvent.request_id == sibling.id,
                                                       AssetRequestEvent.action == "lease_edited"))
    call(client, e, other, "planning", actor="admin", lease={**changes, "lease_payment": "800"})
    assert schedule(db, req)[0].amount == 1350 and item.upgraded_price == 7200


def test_locked_periods_and_rollback(client, controls, db):
    e = controls
    req, lease = order(client, e)
    terms, payments = schedule(db, req)
    payments[0].status, payments[1].adjusted = "approved", True
    payments[2].sent_at = dt.datetime.now(dt.UTC)
    db.commit()
    dates = [p.pay_date for p in payments]
    for months in (1, 2):
        response = call(client, e, req, "planning", actor="h", expected=422, expected_on="2028-01-01",
                        lease={**lease, "lease_months": months})
        assert "Платёж №" in response["detail"]
    assert schedule(db, req)[0].amount == 500
    assert db.get(AssetRequest, req["id"]).expected_on is None
    next_month = periodic._shift(dt.date.today(), 1)
    call(client, e, req, "planning", actor="h", expected=422, lease={**lease, "pay_date": next_month.isoformat()})
    call(client, e, req, "planning", actor="h", lease={**lease, "lease_payment": "600",
                                                      "pay_date": dt.date.today().replace(day=25).isoformat()})
    terms, payments = schedule(db, req)
    assert terms.amount == 600 and terms.day == 25
    assert [p.pay_date for p in payments] == dates and all(p.amount == 500 for p in payments)


def test_future_lease_without_generated_payments(client, controls, db):
    e = controls
    req, lease = order(client, e, start=periodic._shift(dt.date.today(), 6))
    terms, payments = schedule(db, req)
    assert not payments
    original_id = terms.id
    call(client, e, req, "return", actor="admin", stage="financing", comment="Новый срок")
    call(client, e, req, "finance", actor="h", **financing_lease(e, {**lease, "lease_months": 30}))
    call(client, e, req, "legal-approve", actor="lawyer", comment="Проверено")
    terms, payments = schedule(db, req)
    assert not payments and terms.id == original_id and terms.amount == 500
    assert terms.valid_to == periodic._month_end(periodic._shift(terms.valid_from, 29))
    start = periodic._shift(dt.date.today(), 1)
    call(client, e, req, "planning", actor="h", lease={**lease, "pay_date": start.isoformat()})
    terms, payments = schedule(db, req)
    assert terms.id == original_id and [p.period for p in payments] == [start, periodic._shift(start, 1)]


def test_shortening_protects_files_and_paid_total(client, controls, db):
    e = controls
    req, lease = order(client, e)
    terms, payments = schedule(db, req)
    payments[0].status, payments[0].paid_on = "paid", dt.date.today()
    last = payments[-1]
    db.add(PaymentRequestFile(request_id=last.id, filename="payment.pdf", content_type="application/pdf",
                              size=4, data=b"%PDF", uploaded_by=last.created_by))
    db.commit()
    bad = call(client, e, req, "planning", actor="h", expected=422, lease={**lease, "lease_months": 2})
    assert f"№ {last.number}" in bad["detail"]
    bad = call(client, e, req, "planning", actor="h", expected=422, lease={**lease, "lease_payment": "10"})
    assert "меньше уже оплаченной" in bad["detail"]
    assert schedule(db, req)[0].amount == 500
    assert db.scalar(select(PaymentRequestFile.data).where(PaymentRequestFile.request_id == last.id)) == b"%PDF"
    assert db.get(AssetRequest, req["id"]).lease_months == 12


def test_only_this_schedule_changes_and_shared_finance_requires_confirmation(client, controls, db):
    e = controls
    req, lease = order(client, e)
    sibling, _ = order(client, e, req["contract_id"])
    contract = e["post"]("contracts", {"counterparty_id": e["cp"]["id"], "legal_entity_id": e["le"].id,
        "currency_id": e["contract"]["currency_id"], "kind": "leasing", "number": "Л-другой"})
    unrelated, _ = order(client, e, contract["id"])
    other_terms, other_payments = schedule(db, unrelated)
    other_terms.amount = 999  # общий пересчёт изменил бы платежи второго договора
    db.commit()
    call(client, e, req, "return", actor="admin", stage="financing", comment="Срок")
    data = financing_lease(e, {**lease, "lease_months": 36})
    call(client, e, req, "finance", actor="h", expected=422, confirmed_lease_count=1, **data)
    call(client, e, req, "finance", actor="h", confirmed_lease_count=2, **data)
    call(client, e, req, "legal-approve", actor="lawyer", comment="Проверено")
    assert schedule(db, req)[0].amount == 1000
    assert db.get(AssetRequest, sibling["id"]).lease_months == 36
    assert all(p.amount == 500 for p in other_payments)
