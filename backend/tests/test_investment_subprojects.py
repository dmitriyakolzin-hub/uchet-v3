"""Подпроекты, источник финансирования, оплаты и резерв имущества. Данные вымышленные."""
import datetime as dt
from decimal import Decimal

from app.models import AssetRequest, PaymentRequest, User
from sqlalchemy import select

from tests.test_investments import JAN, inv  # noqa: F401
from tests.test_plan_grid import env  # noqa: F401
from tests.test_users import admin  # noqa: F401


def child(client, e, name="Оборудование", limit="200000"):
    response = client.post(e["o"] + "/investment-projects", headers=e["h"], json={
        "name": name, "parent_id": e["project"]["id"], "cfo_id": e["shop"]["id"], "limit_amount": limit,
    })
    assert response.status_code == 201, response.text
    return response.json()


def report(client, e):
    response = client.get(e["o"] + "/reports/investments", headers=e["h"], params=JAN)
    assert response.status_code == 200, response.text
    return response.json()


def test_tree_limits_source_and_scope(client, inv, db, make_org):  # noqa: F811
    e = inv
    root = e["project"]["id"]
    assert client.patch(f"/api/investment-projects/{root}", headers=e["h"],
                        json={"funding_source": "  Собственные средства  ", "funding_party": "  Инвестор Петров  "}).status_code == 200
    sub = child(client, e)
    other = child(client, e, "Ремонт", "300000")
    rows = {r["project_id"]: r for r in report(client, e)["rows"]}
    assert rows[sub["id"]]["funding_source"] == "Собственные средства"
    assert rows[sub["id"]]["funding_party"] == "Инвестор Петров"
    assert rows[sub["id"]]["payment_sources"] == ""
    from tests.test_asset_request_import import upload
    result = upload(client, e, [["Стеллаж", 1, None, e["shop"]["name"], None, None, "1000", None,
                                 "инвестиции", e["project"]["name"] + " / " + sub["name"], None, None]]).json()
    assert not result["errors"], result
    imported = client.get(e["o"] + "/asset-requests", headers=e["h"]).json()
    assert imported[0]["project_id"] == sub["id"]
    assert imported[0]["project_name"] == e["project"]["name"] + " / " + sub["name"]
    response = client.patch(f"/api/investment-projects/{sub['id']}", headers=e["h"],
                            json={"funding_source": "Инвестор Иванов"})
    assert response.status_code == 200
    assert client.post(e["o"] + "/investment-projects", headers=e["h"], json={
        "name": "Лишний", "parent_id": root, "cfo_id": e["shop"]["id"], "limit_amount": "1",
    }).status_code == 422
    assert client.patch(f"/api/investment-projects/{root}", headers=e["h"],
                        json={"limit_amount": "499999"}).status_code == 422
    assert client.patch(f"/api/investment-projects/{root}", headers=e["h"],
                        json={"parent_id": sub["id"]}).status_code == 422
    assert client.post(e["o"] + "/investment-projects", headers=e["h"], json={
        "name": "Третий уровень", "parent_id": sub["id"], "cfo_id": e["shop"]["id"],
    }).status_code == 422
    assert client.patch(f"/api/investment-projects/{other['id']}", headers=e["ceo"],
                        json={"limit_amount": "1"}).status_code == 403
    fd = db.scalar(select(User).where(User.login == "fd"))
    foreign_org = make_org("Другая группа", members=[(fd, "finance_director")])
    o = f"/api/organizations/{foreign_org.id}"
    cfo = client.post(o + "/cfos", headers=e["h"], json={"name": "Другая компания"}).json()
    foreign = client.post(o + "/investment-projects", headers=e["h"],
                          json={"name": "Чужой проект", "cfo_id": cfo["id"]}).json()
    assert client.patch(f"/api/investment-projects/{sub['id']}", headers=e["h"],
                        json={"parent_id": foreign["id"]}).status_code == 422


def operation(client, e, project_id, amount, paid=False):
    acc = {code: key for key, code in e["acc"].items()}
    supplier = {"counterparty": e["cp"]["id"], "contract": e["contract"]["id"]}
    posting = {"debit_account_id": acc["60.01"] if paid else acc["08"],
               "credit_account_id": acc["50"] if paid else acc["60.01"], "amount": amount,
               "debit": supplier if paid else {"cfo": e["shop"]["id"]},
               "credit": {"cfo": e["shop"]["id"], "cash_flow_item": e["art"]["Покупка основных средств"]} if paid else supplier}
    if not paid:
        asset = client.post(e["o"] + "/fixed-assets", headers=e["h"], json={
            "name": "Оборудование", "legal_entity_id": e["le"].id, "cost": amount,
            "useful_life_months": 60, "cfo_id": e["shop"]["id"], "project_id": project_id,
        })
        assert asset.status_code == 201, asset.text
        posting["debit"]["fixed_asset"] = asset.json()["id"]
    response = client.post(e["o"] + "/operations?post=true", headers=e["h"], json={
        "legal_entity_id": e["le"].id, "op_date": "2027-01-15", "project_id": project_id,
        "article_id": e["art"]["Покупка основных средств"] if paid else None, "postings": [posting],
    })
    assert response.status_code == 201, response.text
    return response.json()


def test_rollup_plan_fact_payment_and_drill(client, inv):  # noqa: F811
    e = inv
    sub = child(client, e)
    operation(client, e, sub["id"], "100000")
    operation(client, e, sub["id"], "30000", paid=True)
    response = client.put(f"/api/budget-versions/{e['version']['id']}/cells", headers=e["h"], json={
        "kind": "inv", "project_id": sub["id"],
        "cells": [{"article_id": e["art"]["Инвестиции: оборудование"], "month": 1, "amount": "150000"}],
    })
    assert response.status_code == 200, response.text
    assert client.post(f"/api/budget-versions/{e['version']['id']}/approve", headers=e["h"]).status_code == 200
    data = report(client, e)
    rows = {r["project_id"]: r for r in data["rows"]}
    assert rows[sub["id"]]["parent_id"] == e["project"]["id"]
    for row in (rows[e["project"]["id"]], rows[sub["id"]], data["total"]):
        assert (row["plan"], row["fact"], row["paid"]) == ("150000.00", "100000.00", "30000.00")
    assert data["total"]["limit"] == "500000.00"
    assert rows[sub["id"]]["available"] == "100000.00"
    assert rows[sub["id"]]["payment_sources"] == "Касса: Магазин 1"
    for project in (e["project"]["id"], sub["id"]):
        for part, amount in (("fact", "100000.00"), ("paid", "30000.00")):
            response = client.get(e["o"] + "/reports/lines", headers=e["h"], params={
                **JAN, "project_id": project, "project_part": part, "side": "debit",
                **({"account_id": data["accounts"]["08"]} if part == "fact" else {}),
            })
            assert response.status_code == 200, response.text
            assert response.json()["debit"] == amount


def test_payment_keeps_selected_subproject(client, inv, db):  # noqa: F811
    e = inv
    sub = child(client, e)
    response = client.post(e["o"] + "/payment-requests", headers=e["h"], json={
        "pay_date": "2027-01-15", "legal_entity_id": e["le"].id, "counterparty_id": e["cp"]["id"],
        "article_id": e["art"]["Покупка основных средств"], "amount": "1000", "project_id": sub["id"],
    })
    assert response.status_code == 201, response.text
    req = db.get(PaymentRequest, response.json()["id"])
    req.status = "approved"
    db.commit()
    op = operation(client, e, None, "1000", paid=True)
    response = client.post(f"/api/payment-requests/{req.id}/pay", headers=e["h"], json={
        "paid_on": "2027-01-15", "operation_number": op["number"], "project_id": sub["id"],
    })
    assert response.status_code == 200, response.text
    assert response.json()["project_id"] == sub["id"]
    assert client.get(f"/api/operations/{op['id']}", headers=e["h"]).json()["project_id"] == sub["id"]
    rows = {r["project_id"]: r for r in report(client, e)["rows"]}
    assert rows[sub["id"]]["paid"] == rows[e["project"]["id"]]["paid"] == "1000.00"


def request_record(db, e, project_id, **kwargs):
    user = db.scalar(select(User).where(User.login == "fd"))
    fields = {"organization_id": e["org"].id, "number": 1, "name": "Тестовое имущество", "quantity": 2,
                  "cfo_id": e["shop"]["id"], "legal_entity_id": e["le"].id, "created_by": user.id,
                  "project_id": project_id, "cost_kind": "invest", "estimated_price": Decimal(50000),
                  "price": Decimal(50000), "status": "approved", "needed_on": dt.date(2027, 1, 10),
                  "counterparty_id": e["cp"]["id"], "contract_id": e["contract"]["id"], "purchase_kind": "deferral"}
    fields.update(kwargs)
    req = AssetRequest(**fields)
    db.add(req)
    db.commit()
    return req


def test_partial_receipt_reserve_until_accounting(client, inv, db):  # noqa: F811
    e = inv
    sub = child(client, e)
    req = request_record(db, e, sub["id"])
    for step in (1, 2):
        response = client.post(f"/api/asset-requests/{req.id}/receive", headers=e["h"], json={
            "received_on": "2027-01-10", "quantity": 1, "cfo_id": e["shop"]["id"],
        })
        assert response.status_code == 200, response.text
        before = next(r for r in report(client, e)["rows"] if r["project_id"] == sub["id"])
        assert before["requested"] == ("100000.00" if step == 1 else "50000.00")
        items = client.get(e["o"] + "/asset-items", headers=e["h"]).json()
        item = next(i for i in items if not i["accounting"])
        response = client.post(e["o"] + "/asset-items/account", headers=e["h"], json={
            "ids": [item["id"]], "kind": "fixed_asset", "on_date": "2027-01-10", "useful_life_months": 60,
            "counterparty_id": e["cp"]["id"], "contract_id": e["contract"]["id"],
        })
        assert response.status_code == 200, response.text
        after = next(r for r in report(client, e)["rows"] if r["project_id"] == sub["id"])
        assert after["requested"] == ("50000.00" if step == 1 else "0.00")
        assert after["fact_total"] == ("50000.00" if step == 1 else "100000.00")
        assert after["available"] == "100000.00"
    details = client.get(e["o"] + "/asset-requests", headers=e["h"],
                         params={"project_id": e["project"]["id"]}).json()
    assert len(details) == 1 and details[0]["reserved_amount"] == "0.00"


def test_received_leasing_stays_visible_and_reserved(client, inv, db):  # noqa: F811
    e = inv
    sub = child(client, e, limit="300000")
    request_record(db, e, sub["id"], status="received", purchase_kind="leasing",
                   lease_payment=Decimal(10000), lease_months=24, price=None)
    data = report(client, e)
    rows = {r["project_id"]: r for r in data["rows"]}
    for row in (rows[sub["id"]], rows[e["project"]["id"]], data["total"]):
        assert row["leasing_amount"] == row["requested"] == "240000.00"
        assert Decimal(row["leasing_quantity"]) == 2
        assert row["fact_total"] == "0.00"
    assert rows[sub["id"]]["available"] == "60000.00"
    # Решение о лизинге без договора: количество видно, но оценка не становится стоимостью договора.
    request_record(db, e, sub["id"], number=2, quantity=1, purchase_kind="leasing",
                   lease_payment=None, lease_months=None, contract_id=None)
    row = next(r for r in report(client, e)["rows"] if r["project_id"] == sub["id"])
    assert row["leasing_amount"] == "240000.00"
    assert Decimal(row["leasing_quantity"]) == 3
    assert row["requested"] == "290000.00"


def test_parent_limit_is_checked_for_subproject_request(client, inv, db):  # noqa: F811
    from app.services.asset_route import budget
    e = inv
    sub = child(client, e)
    operation(client, e, e["project"]["id"], "400000")
    req = request_record(db, e, sub["id"])
    result = budget(db, req)
    assert result.limit_left == Decimal("100000.00")


def test_root_request_includes_subproject_fact_and_reserve(client, inv, db):  # noqa: F811
    from app.services.asset_route import budget
    e = inv
    sub = child(client, e)
    operation(client, e, sub["id"], "100000")
    request_record(db, e, sub["id"])
    req = request_record(db, e, e["project"]["id"], number=2)
    result = budget(db, req)
    assert result.limit_left == Decimal("300000.00")


def test_migration_restores_project_for_existing_asset_payment(client, inv, db):  # noqa: F811
    from alembic import command
    from app.db.session import get_engine
    from app.models import Operation

    from tests.conftest import alembic_config

    e = inv
    sub = child(client, e)
    req = request_record(db, e, sub["id"])
    op = operation(client, e, None, "1000", paid=True)
    payment = PaymentRequest(organization_id=e["org"].id, number=1, created_by=req.created_by, direction="out",
                             legal_entity_id=e["le"].id, pay_date=dt.date(2027, 1, 15),
                             amount=Decimal(1000), asset_request_id=req.id, operation_id=op["id"], status="paid",
                             paid_on=dt.date(2027, 1, 15), source="asset")
    db.add(payment)
    db.commit()
    payment_id, project_id = payment.id, sub["id"]
    db.close()
    get_engine().dispose()
    cfg = alembic_config()
    try:
        command.downgrade(cfg, "0084")
        command.upgrade(cfg, "head")
        assert db.get(PaymentRequest, payment_id).project_id == project_id
        assert db.get(Operation, op["id"]).project_id == project_id
    finally:
        db.close()
        command.upgrade(cfg, "head")


# Проверки совместимости с историческим маршрутом заявок.
import pytest as _pytest_legacy
pytestmark = _pytest_legacy.mark.usefixtures("legacy_asset_workflow")
