"""Удаление администратором и совместные фильтры заявок. Данные вымышленные."""

import datetime as dt

import pytest
from sqlalchemy import select

from app.models import AssetItem, AssetReceipt, AssetRequest, Operation, PaymentRequest, PaymentRequestEvent
from tests.test_asset_requests import TODAY, act, opex, to_fd
from tests.test_closing import env as closing_env, operation  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401


def create(client, env, **fields):
    response = client.post(env["o"] + "/asset-requests", headers=env["h"], json={
        "name": "Витрина", "cfo_id": env["office"]["id"], "estimated_price": "100",
        "needed_on": TODAY.isoformat(), **opex(env), **fields,
    })
    assert response.status_code == 201, response.text
    return response.json()


def decide(client, env, req):
    req = to_fd(client, env, act(client, env["h"], req, "submit").json())
    response = act(client, env["h"], req, "approve", legal_entity_id=env["le"].id,
                   counterparty_id=env["cp"]["id"], purchase_kind="prepay", price="100",
                   pay_date=TODAY.isoformat())
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize("state", ["draft", "pending", "revision", "rejected", "approved", "ordered",
                                  "shipped", "delivered", "cancelled"])
def test_admin_delete_after_submission(client, env, db, make_user, headers_for, state):  # noqa: F811
    admin = headers_for(make_user(login="admin", is_admin=True))
    req = create(client, env)
    stored = db.get(AssetRequest, req["id"])
    stored.status = state
    db.commit()
    url = f"/api/asset-requests/{req['id']}"
    assert client.get(url, headers=admin).json()["can_delete"] is True
    if state not in ("draft", "revision", "rejected"):
        assert client.get(url, headers=env["h"]).json()["can_delete"] is False
        assert client.delete(url, headers=env["h"]).status_code == 422
    assert client.delete(url, headers=env["other"]).status_code == 404
    assert client.delete(url, headers=admin).status_code == 204
    assert client.get(url, headers=admin).status_code == 404
    assert client.get(env["o"] + "/asset-requests", headers=admin).json() == []


def test_delete_preserves_paid_sent_and_journal(client, env, db, make_user, headers_for):  # noqa: F811
    admin_user = make_user(login="admin", is_admin=True)
    admin = headers_for(admin_user)
    req = decide(client, env, create(client, env))
    req = act(client, env["h"], req, "delivery", status="ordered").json()
    [pay] = req["payments"]
    op = operation(client, env, TODAY.isoformat())
    paid = client.post(f"/api/payment-requests/{pay['id']}/pay", headers=env["h"], json={
        "paid_on": TODAY.isoformat(), "operation_number": op["number"],
    })
    assert paid.status_code == 200, paid.text
    extra = []
    for number, sent in ((2, False), (3, True)):
        item = PaymentRequest(organization_id=env["org"].id, number=number, direction="out", status="approved",
                              legal_entity_id=env["le"].id,
                              amount="10", created_by=admin_user.id, asset_request_id=req["id"],
                              pay_date=TODAY, source="asset", initiator="finance",
                              sent_at=dt.datetime.now(dt.UTC) if sent else None)
        db.add(item)
        extra.append(item)
    db.commit()
    unpaid_id, sent_id = [p.id for p in extra]
    assert client.delete(f"/api/asset-requests/{req['id']}", headers=admin).status_code == 204
    db.expire_all()
    kept = db.get(PaymentRequest, pay["id"])
    assert (kept.status, kept.asset_request_id, kept.operation_id) == ("paid", None, op["id"])
    assert db.get(Operation, op["id"]).status == "posted"
    assert db.get(PaymentRequest, unpaid_id) is None
    sent = db.get(PaymentRequest, sent_id)
    assert sent.sent_at is not None and sent.asset_request_id is None and sent.status == "approved"
    events = list(db.scalars(select(PaymentRequestEvent).where(PaymentRequestEvent.action == "asset_deleted")))
    assert {e.request_id for e in events} == {pay["id"], sent_id}
    assert all(f"№ {req['number']} (ID {req['id']})" in e.comment for e in events)


def test_received_request_requires_undo_receipt(client, env, db, make_user, headers_for):  # noqa: F811
    admin = headers_for(make_user(login="admin", is_admin=True))
    req = decide(client, env, create(client, env))
    received = act(client, admin, req, "receive", received_on=TODAY.isoformat(), quantity=1)
    assert received.status_code == 200, received.text
    assert received.json()["can_delete"] is False
    receipt = received.json()["receipts"][0]
    response = client.delete(f"/api/asset-requests/{req['id']}", headers=admin)
    assert response.status_code == 422 and "сначала отмените приёмку" in response.json()["detail"]
    db.expire_all()
    assert db.get(AssetReceipt, receipt["id"]) is not None
    assert len(list(db.scalars(select(AssetItem)))) == 1
    assert client.delete(f"/api/asset-receipts/{receipt['id']}", headers=admin).status_code == 200
    assert client.delete(f"/api/asset-requests/{req['id']}", headers=admin).status_code == 204


def test_filters_combine_and_keep_visibility(client, env, db):  # noqa: F811
    root = env["office"]
    shop = env["post"]("cfos", {"name": "Магазин", "parent_id": root["id"]})
    division = env["post"]("executors", {"name": "Техническое отделение"})
    buyer = env["post"]("executors", {"name": "Отдел закупок", "parent_id": division["id"]})
    second_supplier = env["post"]("counterparties", {"name": "Другой поставщик", "kind": "person"})
    matching = create(client, env, name="ВИТРИНА 100%", cfo_id=shop["id"], executor_id=buyer["id"])
    modeled = create(client, env, name="Стеллаж", cfo_id=shop["id"], executor_id=buyer["id"])
    foreign = create(client, env, name="Витрина", cfo_id=env["shop"]["id"], executor_id=division["id"])
    for data, supplier in ((matching, env["cp"]), (modeled, second_supplier), (foreign, env["cp"])):
        stored = db.get(AssetRequest, data["id"])
        stored.counterparty_id = supplier["id"]
        if data == modeled:
            stored.model_name = "ХОЛОДИЛЬНАЯ ВИТРИНА"
    db.commit()
    url = env["o"] + "/asset-requests"

    def ids(h=None, **params):
        response = client.get(url, headers=h or env["h"], params=params)
        assert response.status_code == 200, response.text
        return {r["id"] for r in response.json()}

    assert ids(cfo_id=root["id"]) == {matching["id"], modeled["id"]}
    assert ids(executor_id=division["id"]) == {matching["id"], modeled["id"], foreign["id"]}
    assert ids(search="  витрина  ") == {matching["id"], modeled["id"], foreign["id"]}
    assert ids(search="100%") == {matching["id"]}
    assert ids(search="_") == set()
    assert ids(search="витрина", counterparty_id=env["cp"]["id"], cfo_id=root["id"],
               executor_id=division["id"], status="draft", mine=True) == {matching["id"]}
    assert ids(search="витрина", counterparty_id=env["cp"]["id"], cfo_id=root["id"],
               executor_id=division["id"], status="pending") == set()
    assert ids(env["head"], cfo_id=env["shop"]["id"], counterparty_id=env["cp"]["id"]) == set()
    assert ids(env["head"], search="витрина", executor_id=division["id"]) == {matching["id"], modeled["id"]}
    assert client.get(url, headers=env["other"], params={"search": "витрина"}).status_code == 404
    for key in ("counterparty_id", "cfo_id", "executor_id"):
        assert client.get(url, headers=env["h"], params={key: 999999}).status_code == 404



# Проверки совместимости с историческим маршрутом заявок.
import pytest as _pytest_legacy
pytestmark = _pytest_legacy.mark.usefixtures("legacy_asset_workflow")
