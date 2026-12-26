"""Новый маршрут имущества: роли, предложения, файлы, договор и сохранение оплат."""
import datetime as dt

import pytest
from sqlalchemy import select

from app.models import AssetRequest, Employee, Membership, PaymentRequest, User
from tests.test_assets import member
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401


@pytest.fixture
def procurement(client, env, db, make_user, headers_for):
    buyer_user, buyer = member(db, make_user, headers_for, env, "buyer", "employee")
    person = env["post"]("employees", {"full_name": "Закупщик Тестовый", "user_id": buyer_user.id})
    lawyers = env["post"]("executors", {"name": "Юридическая служба", "code": "2.5."})
    lawyer_user, lawyer = member(db, make_user, headers_for, env, "lawyer", "employee")
    env["post"]("employees", {"full_name": "Юрист Тестовый", "user_id": lawyer_user.id, "executor_id": lawyers["id"]})
    other_user, stranger = member(db, make_user, headers_for, env, "stranger", "employee")
    return {**env, "buyer": buyer, "person": person, "lawyer": lawyer, "stranger": stranger}


def create(client, e):
    r = client.post(e["o"] + "/asset-requests", headers=e["head"], json={"name": "Витрина", "cfo_id": e["office"]["id"], "quantity": 2})
    assert r.status_code == 201, r.text
    assert r.json()["workflow_stage"] == "draft"
    return r.json()


def call(client, e, req, action, actor="ceo", expected=200, **body):
    r = client.post(f"/api/asset-requests/{req['id']}/workflow/{action}", headers=e[actor], json=body or None)
    assert r.status_code == expected, r.text
    return r.json()


def to_finance(client, e):
    req = create(client, e)
    r = client.post(f"/api/asset-requests/{req['id']}/submit", headers=e["head"])
    assert r.status_code == 200 and r.json()["workflow_stage"] == "ceo_review", r.text
    call(client, e, req, "ceo", actor="h", expected=403, decision="selection", employee_id=e["person"]["id"])
    call(client, e, req, "ceo", expected=422, decision="selection")
    call(client, e, req, "ceo", decision="selection", employee_id=e["person"]["id"])
    offer = call(client, e, req, "offers", actor="buyer", expected=201, supplier_name=e["cp"]["name"],
                 counterparty_id=e["cp"]["id"], model_name="Витрина 200", unit_price="100.50", payment_terms="Аванс", delivery_terms="30 дней")
    file = client.post(f"/api/asset-requests/{req['id']}/workflow/files", headers=e["buyer"],
         params={"filename": "КП.pdf", "kind": "offer", "offer_id": offer["id"]}, content=b"%PDF-test")
    assert file.status_code == 201, file.text
    call(client, e, req, "submit-offers", actor="stranger", expected=404)
    call(client, e, req, "submit-offers", actor="buyer")
    # Утверждение замораживает предложения и файлы.
    call(client, e, req, "offers", actor="buyer", expected=422, supplier_name="Другой", model_name="x", unit_price="1")
    call(client, e, req, "review-offer", decision="approve", offer_id=offer["id"])
    return req, offer, file.json()


def financing(e):
    return {"funding_source": "Собственные средства", "legal_entity_id": e["le"].id,
            "counterparty_id": e["cp"]["id"], "purchase_kind": "prepay",
            "pay_date": dt.date.today().isoformat()}


def test_full_workflow_and_legal_rights(client, procurement, db):
    e = procurement
    req, offer, file = to_finance(client, e)
    url = f"/api/asset-requests/{req['id']}"
    # Старые endpoints и ручная смена статуса не обходят CEO и юристов.
    assert client.post(url + "/approve", headers=e["h"], json=financing(e)).status_code == 422
    assert client.post(url + "/delivery", headers=e["h"], json={"status": "ordered"}).status_code == 422
    assert client.post(url + "/receive", headers=e["h"], json={"received_on": dt.date.today().isoformat(), "quantity": 1}).status_code == 403
    call(client, e, req, "finance", actor="buyer", expected=403, **financing(e))
    saved = call(client, e, req, "finance", actor="h", **financing(e))
    assert saved["workflow_stage"] == "legal_review" and saved["payments"] == []
    assert saved["price"] == "100.50"
    legal = client.get(url + "/workflow", headers=e["lawyer"])
    assert legal.status_code == 200 and legal.json()["permissions"]["legal"] is True
    assert client.get(f"/api/asset-request-documents/{file['id']}", headers=e["lawyer"]).content == b"%PDF-test"
    assert client.get(f"/api/asset-request-documents/{file['id']}", headers=e["stranger"]).status_code == 404
    call(client, e, req, "legal-approve", actor="h", expected=403, comment="CFO не юрист")
    ordered = call(client, e, req, "legal-approve", actor="lawyer", contract_id=e["contract"]["id"], comment="Договор проверен")
    assert ordered["workflow_stage"] == "ordered" and ordered["status"] == "ordered"
    assert ordered["payments"][0]["amount"] == "201.00"
    pay = db.get(PaymentRequest, ordered["payments"][0]["id"])
    assert db.get(User, pay.approved_by).login == "fd"  # решение CFO, а не юриста
    call(client, e, req, "legal-approve", actor="lawyer", expected=422)
    sent = client.post(url + "/delivery", headers=e["buyer"], json={"status": "shipped"})
    assert sent.status_code == 200 and sent.json()["workflow_stage"] == "shipped"
    assert len(client.get(url, headers=e["h"]).json()["payments"]) == 1


def test_waiting_retains_stage_and_rejected_offer(client, procurement):
    e = procurement
    req, offer, _ = to_finance(client, e)
    call(client, e, req, "hold", actor="h", decision="waiting", comment="А" * 1001, expected=422)
    held = call(client, e, req, "hold", actor="h", decision="waiting", comment="Ожидаем бюджет")
    assert held["workflow_stage"] == "waiting"
    assert client.get(f"/api/asset-requests/{req['id']}/workflow", headers=e["h"]).json()["resume_stage"] == "financing"
    resumed = call(client, e, req, "ceo", decision="resume")
    assert resumed["workflow_stage"] == "financing"
    call(client, e, req, "finance", actor="h", **financing(e))
    call(client, e, req, "hold", actor="lawyer", decision="financing", comment="Нужна новая редакция договора")
    assert client.get(f"/api/asset-requests/{req['id']}", headers=e["h"]).json()["workflow_stage"] == "financing"


def test_foreign_offer_and_file_freeze(client, procurement):
    e = procurement
    req, offer, file = to_finance(client, e)
    other = create(client, e)
    call(client, e, other, "ceo", decision="selection", employee_id=e["person"]["id"], expected=422)
    wrong = client.post(f"/api/asset-requests/{req['id']}/workflow/files", headers=e["buyer"],
        params={"filename": "КП.pdf", "kind": "offer", "offer_id": offer["id"]}, content=b"changed")
    assert wrong.status_code == 403
    assert client.get(f"/api/asset-request-documents/{file['id']}", headers=e["buyer"]).content == b"%PDF-test"
    assert client.post(f"/api/asset-requests/{other['id']}/submit", headers=e["head"]).status_code == 200
    call(client, e, other, "ceo", decision="selection", employee_id=e["person"]["id"])
    call(client, e, other, "offers", actor="buyer", expected=201, supplier_name="Другой", model_name="Стол", unit_price="300")
    call(client, e, other, "submit-offers", actor="buyer")
    call(client, e, other, "review-offer", decision="approve", offer_id=offer["id"], expected=422)


def test_legal_head_and_inactive_buyer(client, procurement, db, make_user, headers_for):
    e = procurement
    req, _, _ = to_finance(client, e)
    call(client, e, req, "finance", actor="h", **financing(e))
    lawyer = db.scalar(select(Employee).where(Employee.full_name == "Юрист Тестовый"))
    user, legal_head = member(db, make_user, headers_for, e, "legal_head", "executor_head")
    membership = db.get(Membership, (user.id, e["org"].id))
    membership.executor_id = lawyer.executor_id
    db.commit()
    url = f"/api/asset-requests/{req['id']}"
    waiting = client.get(e["o"] + "/asset-requests?to_act=true", headers=legal_head)
    assert waiting.status_code == 200 and [x["id"] for x in waiting.json()] == [req["id"]]
    assert client.post(url + "/workflow/legal-approve", headers=legal_head, json={"contract_id": e["contract"]["id"]}).status_code == 200
    person = db.get(Employee, e["person"]["id"])
    person.is_active = False
    db.commit()
    assert client.post(url + "/delivery", headers=e["buyer"], json={"status": "shipped"}).status_code == 403


def test_leasing_after_legal_approval(client, procurement):
    e = procurement
    req, _, _ = to_finance(client, e)
    contract = e["post"]("contracts", {"counterparty_id": e["cp"]["id"], "legal_entity_id": e["le"].id,
        "currency_id": e["contract"]["currency_id"], "kind": "leasing", "number": "Л-канбан"})
    data = {**financing(e), "funding_source": "Лизинг",
            "purchase_kind": "leasing", "lease_payment": "500", "lease_months": 12}
    call(client, e, req, "finance", actor="h", **data)
    ordered = call(client, e, req, "legal-approve", actor="lawyer", contract_id=contract["id"], comment="Договор лизинга согласован")
    assert ordered["workflow_stage"] == "ordered"
    assert ordered["payments"] and all(p["amount"] == "500.00" for p in ordered["payments"])


def test_lessor_and_contract_added_later(client, procurement, db):
    from app.models import Contract
    from app.models.asset import AssetRequestOffer
    e = procurement
    req, offer, _ = to_finance(client, e)
    lessor = e["post"]("counterparties", {"name": "Лизинговая компания", "kind": "person"})
    project = e["post"]("investment-projects", {"name": "Развитие", "cfo_id": e["office"]["id"]})
    subproject = e["post"]("investment-projects", {"name": "Витрины", "parent_id": project["id"], "cfo_id": e["office"]["id"]})
    data = {**financing(e), "funding_source": "Лизинг", "purchase_kind": "leasing",
            "counterparty_id": lessor["id"], "contract_id": None, "pay_date": None, "project_id": subproject["id"]}
    saved = call(client, e, req, "finance", actor="h", **data)
    assert saved["workflow_stage"] == "legal_review" and saved["contract_id"] is None
    assert saved["counterparty_id"] == lessor["id"] and saved["payments"] == []
    assert saved["project_id"] == subproject["id"] and saved["cost_kind"] == "invest"
    assert db.get(AssetRequestOffer, offer["id"]).counterparty_id == e["cp"]["id"]
    assert len(list(db.scalars(select(Contract)))) == 1  # договор автоматически не создаётся
    call(client, e, req, "legal-approve", actor="lawyer", comment="Пока нет договора", expected=422)
    call(client, e, req, "legal-approve", actor="h", comment="Пока нет договора", expected=403)
    call(client, e, req, "hold", actor="lawyer", decision="financing", comment="Уточните параметры лизинга")
    data.pop("project_id")  # старый клиент без поля проекта сохраняет уже выбранный подпроект
    saved = call(client, e, req, "finance", actor="h", **data)
    assert saved["project_id"] == subproject["id"]
    contract = call(client, e, req, "contracts", actor="lawyer", expected=201,
        currency_id=e["contract"]["currency_id"], number="Л-позже")
    assert contract["counterparty_id"] == lessor["id"] and contract["kind"] == "leasing"
    call(client, e, req, "legal-approve", actor="lawyer", expected=422, comment="Не заполнены условия CFO")
    call(client, e, req, "hold", actor="lawyer", decision="financing", comment="Уточните платёж и срок")
    data.pop("contract_id")
    data.update(pay_date=dt.date.today().isoformat(), lease_payment="500", lease_months=12)
    saved = call(client, e, req, "finance", actor="h", **data)
    assert saved["workflow_stage"] == "legal_review" and saved["counterparty_id"] == lessor["id"]
    ordered = call(client, e, req, "legal-approve", actor="lawyer", comment="Договор проверен")
    assert ordered["workflow_stage"] == "ordered" and ordered["payments"]
    assert all(db.get(PaymentRequest, p["id"]).counterparty_id == lessor["id"] for p in ordered["payments"])
    assert all(db.get(PaymentRequest, p["id"]).project_id == subproject["id"] for p in ordered["payments"])


def test_finance_subproject_scope_and_payment_link(client, procurement, db, make_org):
    e = procurement
    req, _, _ = to_finance(client, e)
    fd = db.scalar(select(User).where(User.login == "fd"))
    foreign = make_org("Чужие инвестиции", members=[(fd, "finance_director")])
    base = f"/api/organizations/{foreign.id}"
    cfo = client.post(base + "/cfos", headers=e["h"], json={"name":"Чужой ЦФО"}).json()
    project = client.post(base + "/investment-projects", headers=e["h"], json={"name":"Чужой проект","cfo_id":cfo["id"]}).json()
    call(client, e, req, "finance", actor="h", expected=422, **{**financing(e), "project_id":project["id"]})
    root = e["post"]("investment-projects", {"name":"Торговля","cfo_id":e["office"]["id"]})
    sub = e["post"]("investment-projects", {"name":"Зал","parent_id":root["id"],"cfo_id":e["office"]["id"]})
    saved = call(client, e, req, "finance", actor="h", **{**financing(e), "project_id":sub["id"]})
    assert saved["project_id"] == sub["id"]
    ordered = call(client, e, req, "legal-approve", actor="lawyer", contract_id=e["contract"]["id"], comment="Проверено")
    assert db.get(PaymentRequest, ordered["payments"][0]["id"]).project_id == sub["id"]


def test_finance_contract_and_lessor_validation(client, procurement):
    e = procurement
    req, _, _ = to_finance(client, e)
    call(client, e, req, "finance", actor="h", expected=422, **{**financing(e), "contract_id": e["contract"]["id"]})
    data = {**financing(e), "funding_source": "Лизинг", "purchase_kind": "leasing", "contract_id": None,
            "counterparty_id": None}
    call(client, e, req, "finance", actor="h", expected=422, **data)
    other = e["post"]("counterparties", {"name": "Другой лизингодатель", "kind": "person"})
    contract = e["post"]("contracts", {"counterparty_id": other["id"], "legal_entity_id": e["le"].id,
        "currency_id": e["contract"]["currency_id"], "kind": "leasing", "number": "Л-чужой"})
    data.update(counterparty_id=e["cp"]["id"], lease_payment="500", lease_months=12)
    call(client, e, req, "finance", actor="h", **data)
    call(client, e, req, "contract", actor="lawyer", expected=422, contract_id=contract["id"])


def test_legal_creates_and_saves_contract_before_approval(client, procurement, db):
    from app.models import Contract
    e = procurement
    req, _, _ = to_finance(client, e)
    call(client, e, req, "finance", actor="h", **financing(e))
    data = {"number":"Ю-2027", "currency_id":e["contract"]["currency_id"], "contract_date":"2027-01-10"}
    call(client, e, req, "contracts", actor="h", expected=403, **data)
    call(client, e, req, "contracts", actor="buyer", expected=403, **data)
    call(client, e, req, "contracts", actor="stranger", expected=404, **data)
    call(client, e, req, "contracts", actor="lawyer", expected=422, **{**data,"currency_id":999999})
    call(client, e, req, "legal-approve", actor="lawyer", expected=422, comment="Не выбран договор")
    call(client, e, req, "contract", actor="lawyer", expected=422, contract_id=999999)
    call(client, e, req, "contract", actor="h", expected=403, contract_id=e["contract"]["id"])
    contract = call(client, e, req, "contracts", actor="lawyer", expected=201, **data)
    assert (contract["counterparty_id"],contract["legal_entity_id"],contract["kind"]) == (e["cp"]["id"],e["le"].id,"supplier")
    stored = db.get(AssetRequest, req["id"])
    assert stored.contract_id == contract["id"] and stored.workflow_stage == "legal_review"
    assert stored.legal_approved_by is None and not list(db.scalars(select(PaymentRequest)))
    call(client, e, req, "contract", actor="lawyer", contract_id=None)
    db.refresh(stored)
    assert db.get(AssetRequest,req["id"]).contract_id is None
    assert db.get(Contract,contract["id"]) is not None
    ordered = call(client, e, req, "legal-approve", actor="lawyer", contract_id=contract["id"], comment="Проверен юристом")
    assert db.get(PaymentRequest,ordered["payments"][0]["id"]).contract_id == contract["id"]
    call(client, e, req, "contract", actor="lawyer", expected=422, contract_id=e["contract"]["id"])
    call(client, e, req, "contracts", actor="lawyer", expected=422, **data)


def test_supplier_created_in_selection_and_offer_uses_directory_name(client, procurement):
    e = procurement
    req = create(client,e)
    client.post(f"/api/asset-requests/{req['id']}/submit",headers=e["head"])
    call(client,e,req,"ceo",decision="selection",employee_id=e["person"]["id"])
    data = {"name":"Новый поставщик витрин","kind":"person"}
    call(client,e,req,"suppliers",actor="h",expected=403,**data)
    supplier = call(client,e,req,"suppliers",actor="buyer",expected=201,**data)
    assert supplier["is_supplier"] and supplier["organization_id"] == e["org"].id
    offer = call(client,e,req,"offers",actor="buyer",expected=201,counterparty_id=supplier["id"],
        supplier_name="Не то название",model_name="Витрина",unit_price="100")
    details = client.get(f"/api/asset-requests/{req['id']}/workflow",headers=e["buyer"]).json()
    assert details["offers"][0]["supplier_name"] == supplier["name"]
    call(client,e,req,"submit-offers",actor="buyer")
    call(client,e,req,"suppliers",actor="buyer",expected=422,**data)
    call(client,e,req,"review-offer",decision="approve",offer_id=offer["id"])
    call(client,e,req,"suppliers",actor="buyer",expected=403,**data)
    call(client,e,req,"suppliers",actor="h",expected=201,name="Лизинговая компания",kind="person")


def test_migration_preserves_order_and_paid_request(client, procurement, db):
    from alembic import command
    from tests.conftest import alembic_config
    from app.models import PaymentRequestFile
    e = procurement
    req = create(client, e)
    stored = db.get(AssetRequest, req["id"])
    stored.status, stored.workflow_stage = "ordered", None
    stored.price, stored.counterparty_id, stored.legal_entity_id = "100.50", e["cp"]["id"], e["le"].id
    stored.purchase_kind = "prepay"
    fd = db.scalar(select(User).where(User.login == "fd"))
    pay = PaymentRequest(organization_id=e["org"].id, number=1, direction="out", legal_entity_id=e["le"].id,
          amount="140.70", created_by=fd.id, asset_request_id=stored.id, status="paid", source="asset",
          initiator="finance", paid_on=dt.date.today(), pay_date=dt.date.today(), description="Ранее уплаченный аванс")
    db.add(pay); db.flush()
    file = PaymentRequestFile(request_id=pay.id, filename="Аванс.pdf", content_type="application/pdf", size=4,
                              data=b"%PDF", uploaded_by=fd.id)
    db.add(file); db.commit()
    pay_id, file_id, request_id = pay.id, file.id, stored.id
    db.rollback()
    try:
        command.downgrade(alembic_config(), "0085")
        command.upgrade(alembic_config(), "head")
    finally:
        command.upgrade(alembic_config(), "head")
    db.expire_all()
    migrated, preserved = db.get(AssetRequest, request_id), db.get(PaymentRequest, pay_id)
    assert (migrated.number, migrated.status, migrated.workflow_stage) == (req["number"], "ordered", "ordered")
    assert migrated.workflow_migrated and migrated.selected_offer_id is not None
    assert migrated.offer_approved_by is None  # не приписываем прежнее решение CEO
    assert (preserved.status, str(preserved.amount), preserved.asset_request_id) == ("paid", "140.70", request_id)
    assert db.get(PaymentRequestFile, file_id).data == b"%PDF"
    from app.models.asset import AssetRequestPaymentPlan
    plan = db.scalar(select(AssetRequestPaymentPlan).where(AssetRequestPaymentPlan.payment_request_id == pay_id))
    assert plan.request_id == request_id and str(plan.amount) == "140.70"
