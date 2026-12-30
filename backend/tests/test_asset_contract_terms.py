"""Один договор на несколько заявок и партий."""
import datetime as dt
from decimal import Decimal

from sqlalchemy import select

from app.models import AssetItem, AssetReceipt, AssetRequest, Contract, ContractPayment, PaymentRequest
from app.models.asset import AssetRequestOffer
from app.services import asset_lease_contracts as common, leasing, periodic
from tests.test_asset_bulk_receipts import controls, document, receive_body  # noqa: F401
from tests.test_asset_procurement import call, financing, procurement, to_finance  # noqa: F401
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_lease_changes import order, schedule
from tests.test_payment_requests import env  # noqa: F401


def create_contract(e):
    return e["post"]("contracts", {"counterparty_id": e["cp"]["id"], "legal_entity_id": e["le"].id,
        "currency_id": e["contract"]["currency_id"], "kind": "leasing", "number": "Л-общий"})["id"]


def conditions():
    first = dt.date.today().replace(day=12)
    return dict(lease_monthly="500.01", lease_months=12, lease_first_on=first.isoformat(),
                lease_advance="1200.00", lease_advance_on=first.replace(day=2).isoformat(),
                lease_buyout="99.99", lease_buyout_on=periodic._shift(first, 12).isoformat())


def configure(client, e, cid, expected=200, actor="h", **values):
    r = client.put(f"/api/contracts/{cid}/asset-lease", headers=e[actor], json={**conditions(), **values})
    assert r.status_code == expected, r.text
    return r.json()


def finance(client, e, db, cid, qty=2, price=None):
    req, _, _ = to_finance(client, e)
    row = db.get(AssetRequest, req["id"])
    row.quantity = qty
    if price is not None:
        db.get(AssetRequestOffer, row.selected_offer_id).unit_price = Decimal(price)
    db.commit()
    data = {**financing(e), "purchase_kind": "leasing", "funding_source": "Лизинг",
            "contract_id": cid, "pay_date": None}
    return call(client, e, req, "finance", actor="h", **data)


def approve(client, e, req):
    return call(client, e, req, "legal-approve", actor="lawyer", comment="Согласовано")


def payments(db, cid):
    db.expire_all()
    return list(db.scalars(select(PaymentRequest).where(PaymentRequest.contract_id == cid)
                           .order_by(PaymentRequest.id)))


def test_one_contract_two_batches_and_no_duplicate_payments(client, controls, db):
    e = controls
    cid = create_contract(e)
    configure(client, e, cid)
    first = finance(client, e, db, cid)
    assert first["contract_id"] == cid and first["lease_payment"] is None and not payments(db, cid)
    first = approve(client, e, first)
    assert first["total"] == "7300.11"
    initial = payments(db, cid)
    assert len(initial) == 5
    assert {p.lease_part: p.amount for p in initial if p.lease_part} == {"advance": 1200, "buyout": Decimal("99.99")}
    upfront = next(p for p in initial if p.lease_part == "advance")
    upfront.status, upfront.paid_on = "paid", dt.date.today()
    db.commit()
    url = f"/api/asset-requests/{first['id']}/receive"
    rec = client.post(url, headers=e["h"], json=receive_body(e, document(client, e, first), quantity=2))
    assert rec.status_code == 200, rec.text
    second = approve(client, e, finance(client, e, db, cid, qty=1))
    after = payments(db, cid)
    assert [p.id for p in initial] == [p.id for p in after]
    assert len(second["payments"]) == 5 and upfront.status == "paid"
    a, b = [db.get(AssetRequest, r["id"]) for r in (first, second)]
    assert a.periodic_id == b.periodic_id and a.lease_payment + b.lease_payment == Decimal("500.01")
    assert a.lease_total_share == Decimal("4866.74") and b.lease_total_share == Decimal("2433.37")
    item = db.scalar(select(AssetItem).join(AssetReceipt, AssetReceipt.id == AssetItem.receipt_id)
                     .where(AssetReceipt.request_id == a.id))
    assert item.upgraded_price == Decimal("2433.37")
    assert leasing.remaining_by_item(db, [item])[item.id] == Decimal("2033.37")
    view = client.get(e["o"] + "/leasing", headers=e["h"]).json()
    c = next(v for v in view if v["id"] == cid)
    assert c["shared"] and c["total"] == "7300.11" and c["paid"] == "1200.00" and c["remaining"] == "6100.11"
    configure(client, e, cid, confirmed_count=2, lease_monthly="600")
    assert len(payments(db, cid)) == 5 and upfront.status == "paid"
    assert a.lease_payment == 400 and b.lease_payment == 200
    configure(client, e, cid, 422, confirmed_count=2, lease_advance="1199", lease_monthly="555")
    assert db.get(Contract, cid).lease_monthly == 600
    call(client, e, second, "planning", actor="h", expected_on="2027-01-02")
    call(client, e, second, "planning", actor="h", expected=422,
         lease={"lease_payment": "77", "lease_months": 2, "pay_date": dt.date.today().isoformat()})
    assert client.delete(f"/api/asset-requests/{b.id}", headers=e["admin"]).status_code == 204
    assert len(payments(db, cid)) == 5 and a.lease_total_share == Decimal("8499.99")
    assert upfront.status == "paid" and a.lease_payment == 600


def test_explicit_transition_keeps_existing_paid_and_calendar(client, controls, db):
    e = controls
    req, _ = order(client, e)
    cid = req["contract_id"]
    second, _ = order(client, e, cid, amount="300")
    terms, old = schedule(db, req)
    assert terms.amount == 800 and db.get(Contract, cid).lease_monthly is None
    old[0].status, old[0].paid_on = "paid", dt.date.today()
    db.commit()
    info = client.get(f"/api/contracts/{cid}/asset-lease", headers=e["h"]).json()
    assert len(info["members"]) == 2 and Decimal(info["monthly"]) == 800
    configure(client, e, cid, 422)
    assert len(payments(db, cid)) == 3 and db.get(Contract, cid).lease_monthly is None
    configure(client, e, cid, confirmed_count=2)
    all_rows = payments(db, cid)
    assert len(all_rows) == 5 and all_rows[0].id == old[0].id and all_rows[0].amount == 800
    assert all_rows[0].status == "paid"
    assert schedule(db, second)[0].id == terms.id and terms.amount == Decimal("500.01")
    call(client, e, req, "return", actor="admin", stage="financing", comment="Ещё раз")
    call(client, e, req, "finance", actor="h", **{**financing(e), "purchase_kind": "leasing", "pay_date": None})
    approve(client, e, req)
    assert [p.id for p in payments(db, cid)] == [p.id for p in all_rows]


def test_contract_permissions_and_no_duplicate_schedule(client, controls, db):
    e = controls
    cid = create_contract(e)
    configure(client, e, cid, 403, actor="lawyer")
    configure(client, e, cid, 422, lease_advance_on=None)
    configure(client, e, cid, 422, lease_buyout_on=None)
    configure(client, e, cid, 422, lease_months=121)
    configure(client, e, cid, 422, lease_monthly="0")
    configure(client, e, cid, actor="admin", lease_advance="0", lease_buyout="0")
    req = approve(client, e, finance(client, e, db, cid))
    assert len(payments(db, cid)) == 3
    term_id = db.get(AssetRequest, req["id"]).periodic_id
    assert client.delete(f"/api/contract-payments/{term_id}", headers=e["h"]).status_code == 422
    assert db.get(ContractPayment, term_id)
    configure(client, e, cid, confirmed_count=1)
    assert len(payments(db, cid)) == 5
    configure(client, e, cid, confirmed_count=1, lease_advance="0", lease_buyout="0")
    assert len(payments(db, cid)) == 3


def test_supplier_contract_reusable_separate_payments(client, controls, db):
    e = controls
    cid = e["contract"]["id"]
    for _ in range(2):
        req, _, _ = to_finance(client, e)
        data = {**financing(e), "contract_id": cid}
        result = call(client, e, req, "finance", actor="h", **data)
        assert result["contract_id"] == cid and not result["payments"]
        approved = approve(client, e, req)
        assert len(approved["payments"]) == 1
    rows = payments(db, cid)
    assert len(rows) == 2 and rows[0].asset_request_id != rows[1].asset_request_id
    assert all(p.amount == 201 and not p.lease_part for p in rows)


def test_distribution_rounding():
    assert common.split(Decimal("100.01"), [1, 1, 1]) == [Decimal("33.34"), Decimal("33.34"), Decimal("33.33")]
    assert common.split(Decimal("0.01"), [1, 3]) == [0, Decimal("0.01")]


def test_price_times_qty_and_same_day_payments(client, controls, db):
    e = controls
    cid = create_contract(e)
    day = dt.date.today().replace(day=15).isoformat()
    configure(client, e, cid, lease_first_on=day, lease_monthly="1000", lease_months=1,
              lease_advance="100", lease_advance_on=day, lease_buyout="100", lease_buyout_on=day)
    first = approve(client, e, finance(client, e, db, cid, qty=2, price="100"))
    second = approve(client, e, finance(client, e, db, cid, qty=1, price="300"))
    assert len(payments(db, cid)) == 3
    assert db.get(AssetRequest, first["id"]).lease_total_share == 480
    assert db.get(AssetRequest, second["id"]).lease_total_share == 720
    assert {p["lease_part"] for p in second["payments"]} == {None, "advance", "buyout"}
    assert client.patch(f"/api/contracts/{cid}", headers=e["h"], json={"kind": "supplier"}).status_code == 422
    assert client.get(f"/api/contracts/{cid}/asset-lease", headers=e["ceo"]).status_code == 403
    assert client.delete(f"/api/asset-requests/{second['id']}", headers=e["admin"]).status_code == 204
    rows = payments(db, cid)
    upfront = next(p for p in rows if p.lease_part == "advance")
    upfront.status, upfront.paid_on = "paid", dt.date.today()
    db.commit()
    assert client.delete(f"/api/asset-requests/{first['id']}", headers=e["admin"]).status_code == 422
    assert len(payments(db, cid)) == 3 and db.get(AssetRequest, first["id"]).lease_total_share == 1200


def test_legal_creates_one_contract_then_cfo_sets_conditions(client, controls, db):
    e = controls
    req, _, _ = to_finance(client, e)
    data = {**financing(e), "purchase_kind": "leasing", "pay_date": None}
    call(client, e, req, "finance", actor="h", **data)
    contract = call(client, e, req, "contracts", actor="lawyer", expected=201,
                    number="Л-через юристов", currency_id=e["contract"]["currency_id"])
    configure(client, e, contract["id"])
    assert not payments(db, contract["id"])
    approved = approve(client, e, req)
    assert approved["lease_total_share"] == "7300.11"
    assert len(approved["payments"]) == 5
    assert client.delete(f"/api/asset-requests/{req['id']}", headers=e["admin"]).status_code == 204
    assert not payments(db, contract["id"])
    assert db.get(Contract, contract["id"]).lease_monthly == Decimal("500.01")


def test_upgrade_preserves_legacy_contract_and_payments(client, controls, db):
    from alembic import command
    from tests.conftest import alembic_config

    req, _ = order(client, controls)
    terms, old = schedule(db, req)
    old[0].status, old[0].paid_on = "paid", dt.date.today()
    ids, terms_id = [p.id for p in old], terms.id
    db.commit()
    db.close()
    config = alembic_config()
    command.downgrade(config, "0088")
    command.upgrade(config, "head")
    current, rows = schedule(db, req)
    assert current.id == terms_id and current.amount == 500
    assert [p.id for p in rows] == ids and rows[0].status == "paid"
    assert db.get(Contract, req["contract_id"]).lease_monthly is None
    assert db.get(AssetRequest, req["id"]).lease_total_share is None


def test_missing_historical_price_requires_explicit_basis(client, controls, db):
    e = controls
    r, _ = order(client, e)
    cid = r["contract_id"]
    other, _ = order(client, e, cid)
    row = db.get(AssetRequest, r["id"])
    row.price = None
    db.commit()
    before = client.get(f"/api/contracts/{cid}/asset-lease", headers=e["h"]).json()
    assert [entry["id"] for entry in before["basis"]] == [r["id"]]
    configure(client, e, cid, 422, confirmed_count=2)
    configure(client, e, cid, 422, confirmed_count=2, basis_prices={str(other["id"]): "999"})
    assert len(payments(db, cid)) == 3 and db.get(Contract, cid).lease_monthly is None
    configure(client, e, cid, confirmed_count=2, basis_prices={str(r["id"]): "201"})
    assert len(payments(db, cid)) == 5
    assert row.price is None and row.lease_basis_price == 201 and row.lease_total_share == Decimal("4866.74")
