"""Сбор нескольких заявок в договор без согласования и без преждевременных оплат."""
from sqlalchemy import select

from app.models import AssetRequest, Contract, Counterparty, LegalEntity
from tests.test_asset_bulk_receipts import controls, ordered  # noqa: F401
from tests.test_asset_contract_terms import approve, configure, payments
from tests.test_asset_procurement import call, create, financing, procurement, to_finance  # noqa: F401
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401


def group(client, e, rows, actor="h", expected=200, **values):
    result = client.post(e["o"] + "/asset-requests/workflow/bulk-contract", headers=e[actor],
                         json={"ids": [r["id"] for r in rows], **values})
    assert result.status_code == expected, result.text
    return result.json()


def new(e, **values):
    return {"number": "Г-27", "contract_date": "2027-01-03", "kind": "supplier", "legal_entity_id": e["le"].id,
            "counterparty_id": e["cp"]["id"], "currency_id": e["contract"]["currency_id"], **values}


def test_mixed_stages_existing_supply_preserves_approvals_and_payments(client, controls, db):
    e = controls
    a, b = [to_finance(client, e)[0] for _ in range(2)]
    cid = e["contract"]["id"]
    call(client, e, b, "finance", actor="h", **financing(e))
    url = e["o"] + "/asset-requests"
    listing = client.get(url, headers=e["lawyer"]).json()
    for path in ("/api/currencies", e["o"] + "/contracts", e["o"] + "/counterparties", e["o"] + "/legal-entities"):
        assert client.get(path, headers=e["lawyer"]).status_code == 200
    assert {r["id"] for r in listing} == {a["id"], b["id"]}
    assert all(r["selected_supplier_id"] == e["cp"]["id"] for r in listing)
    for actor in ("ceo", "buyer", "stranger", "head"):
        group(client, e, [a, b], actor, 403, contract_id=cid)
        group(client, e, [a, b], actor, 403, new_contract=new(e))
    result = group(client, e, [a, b], "lawyer", contract_id=cid)
    assert result["changed"] == 2 and result["contract"]["id"] == cid
    assert group(client, e, [a, b], "admin", contract_id=cid)["changed"] == 0
    assert not payments(db, cid)
    rows = client.get(url, headers=e["h"], params={"contract_id": cid}).json()
    assert {r["workflow_stage"] for r in rows} == {"financing", "legal_review"}
    call(client, e, a, "finance", actor="lawyer", expected=403, **financing(e))
    call(client, e, b, "legal-approve", actor="h", expected=403, comment="Проверено")
    assert call(client, e, a, "finance", actor="h", **financing(e))["contract_id"] == cid
    for req in (a, b):
        assert approve(client, e, req)["workflow_stage"] == "ordered"
    assert {p.asset_request_id for p in payments(db, cid)} == {a["id"], b["id"]}


def test_create_lease_different_lessor_and_one_schedule(client, controls, db):
    e = controls
    a, b = [to_finance(client, e)[0] for _ in range(2)]
    lessor = e["post"]("counterparties", {"name": "Лизингодатель", "kind": "person"})["id"]
    data = new(e, kind="leasing", counterparty_id=lessor)
    cid = group(client, e, [a, b], "h", new_contract=data)["contract"]["id"]
    assert group(client, e, [a, b], "lawyer", contract_id=cid)["changed"] == 0
    group(client, e, [a, b], "h", 422, new_contract=data)
    group(client, e, [a, b], "admin", 422, contract_id=e["contract"]["id"])
    configure(client, e, cid)
    assert not payments(db, cid)
    for req in (a, b):
        r = db.get(AssetRequest, req["id"])
        assert (r.contract_id, r.counterparty_id, r.purchase_kind) == (cid, lessor, "leasing")
        call(client, e, req, "finance", actor="h", **{**financing(e), "purchase_kind": "leasing",
             "funding_source": "Лизинг", "counterparty_id": lessor, "pay_date": None})
        approve(client, e, req)
    pay = payments(db, cid)
    assert len(pay) == 5 and sum(bool(p.lease_part) for p in pay) == 2
    assert len({db.get(AssetRequest, req["id"]).periodic_id for req in (a, b)}) == 1


def test_atomic_new_supply_checked_replacement_and_stages(client, controls, db):
    e = controls
    a, b = [to_finance(client, e)[0] for _ in range(2)]
    draft = create(client, e)
    cid = e["contract"]["id"]
    for rows in ([a], [b, b], [a, draft]):
        group(client, e, rows, "admin", 422, contract_id=cid)
    group(client, e, [a, {"id": 999999}], "h", 404, contract_id=cid)
    group(client, e, [a, b], "h", 422, contract_id=cid, new_contract=new(e))
    group(client, e, [a, b], "lawyer", 422, contract_id=999999)
    other = e["post"]("counterparties", {"name": "Другой поставщик", "kind": "person"})["id"]
    group(client, e, [a, b], "h", 422, new_contract=new(e, counterparty_id=other))
    call(client, e, b, "finance", actor="h", contract_id=cid, **financing(e))
    error = group(client, e, [a, b], "lawyer", 422, new_contract=new(e))
    assert str(b["number"]) in error["detail"]
    assert db.scalar(select(Contract).where(Contract.number == "Г-27")) is None
    assert db.get(AssetRequest, a["id"]).contract_id is None
    group(client, e, [a, b], "admin", 422, new_contract=new(e), replacements={b["id"]: 999999})
    result = group(client, e, [a, b], "lawyer", new_contract=new(e), replacements={b["id"]: cid})
    assert result["changed"] == 2 and not payments(db, result["contract"]["id"])
    assert group(client, e, [a, b], "h", contract_id=result["contract"]["id"])["changed"] == 0


def test_returned_request_with_payments_protected(client, controls, db):
    e = controls
    a = to_finance(client, e)[0]
    b, _ = ordered(client, e, db)
    cid = e["contract"]["id"]
    call(client, e, b, "return", actor="admin", stage="legal_review", comment="Проверить")
    group(client, e, [a, b], "admin", 422, new_contract=new(e), replacements={b["id"]: cid})
    assert [p.id for p in payments(db, cid)] == [b["payments"][0]["id"]]
    assert db.get(AssetRequest, a["id"]).contract_id is None
    assert db.get(AssetRequest, b["id"]).contract_id == cid
    assert db.scalar(select(Contract).where(Contract.number == "Г-27")) is None


def test_only_active_org_contracts_and_parties(client, controls, db, make_org):
    e = controls
    data = new(e)
    rows = [to_finance(client, e)[0] for _ in range(2)]
    org = make_org("Соседняя организация")
    le = LegalEntity(organization_id=org.id, short_name="Б", full_name="ООО Б", inn="7701234568")
    cp = Counterparty(organization_id=org.id, name="Сосед", kind="person")
    db.add_all([le, cp])
    db.flush()
    foreign = Contract(organization_id=org.id, counterparty_id=cp.id, legal_entity_id=le.id,
                       number="Ч-1", currency_id=data["currency_id"], kind="supplier")
    db.add(foreign)
    db.get(Contract, e["contract"]["id"]).is_active = False
    db.commit()
    for cid in (foreign.id, e["contract"]["id"]):
        group(client, e, rows, "admin", 422, contract_id=cid)
    for invalid in ({"legal_entity_id": le.id}, {"counterparty_id": cp.id}, {"currency_id": 999999},
                    {"kind": "customer"}):
        group(client, e, rows, "admin", 422, new_contract={**data, **invalid})
    assert group(client, e, rows, "admin", new_contract=data)["changed"] == 2
