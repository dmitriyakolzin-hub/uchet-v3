"""Возвраты, массовые этапы и партийная приёмка. Только вымышленные данные."""
import datetime as dt

import pytest
from sqlalchemy import select

from app.models import AssetItem, AssetReceipt, AssetRequest, FixedAsset, PaymentRequest, User
from tests.test_asset_procurement import procurement, create, to_finance, call, financing  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401
from tests.test_closing import env as closing_env  # noqa: F401


@pytest.fixture
def controls(procurement, make_user, headers_for):
    return {**procurement, "admin":headers_for(make_user(login="administrator",is_admin=True))}


def ordered(client,e,db,quantity=2):
    req,offer,_=to_finance(client,e)
    if quantity!=2:
        db.get(AssetRequest,req["id"]).quantity=quantity
        db.commit()
    call(client,e,req,"finance",actor="h",**financing(e))
    return call(client,e,req,"legal-approve",actor="lawyer",contract_id=e["contract"]["id"],comment="Проверен"),offer


def document(client,e,req):
    r=client.post(f"/api/asset-requests/{req['id']}/workflow/files",headers=e["h"],
        params={"kind":"supply","filename":"УПД-тест.pdf"},content=b"%PDF-test-supplier")
    assert r.status_code==201,r.text
    return r.json()["id"]


def receive_body(e,doc_id=None,quantity=1):
    return {"received_on":"2027-01-15","quantity":quantity,"employee_id":e["person"]["id"],
        "mol_id":e["person"]["id"],"cfo_id":e["office"]["id"],"status":"stock",
        "document_number":"УПД-15","document_date":"2027-01-15","supplier_document_id":doc_id}


def test_admin_return_keeps_payments_contract_and_files(client,controls,db):
    e=controls
    req,offer=ordered(client,e,db)
    payment=req["payments"][0]
    pay=client.post(f"/api/payment-requests/{payment['id']}/pay",headers=e["h"],json={"paid_on":dt.date.today().isoformat()})
    assert pay.status_code==200,pay.text
    original=client.get(f"/api/asset-requests/{req['id']}/workflow",headers=e["admin"]).json()
    call(client,e,req,"return",expected=403,stage="financing",comment="Поправить")
    back=call(client,e,req,"return",actor="admin",stage="financing",comment="Уточнить источник")
    assert back["workflow_stage"]=="financing" and back["contract_id"]==e["contract"]["id"]
    assert back["payments"][0]["id"]==payment["id"] and back["payments"][0]["status"]=="paid"
    details=client.get(f"/api/asset-requests/{req['id']}/workflow",headers=e["admin"]).json()
    assert details["files"]==original["files"] and details["selected_offer_id"]==offer["id"]
    assert details["legal_at"] is None and details["financing_at"] is None
    call(client,e,req,"return",actor="admin",expected=422,stage="legal_review",comment="Нельзя вперёд")
    call(client,e,req,"finance",actor="h",**financing(e))
    again=call(client,e,req,"legal-approve",actor="lawyer",comment="Повторно проверен")
    assert [p["id"] for p in again["payments"]]==[payment["id"]]
    call(client,e,req,"return",actor="admin",stage="draft",comment="Исправить обоснование")
    edit=client.put(f"/api/asset-requests/{req['id']}",headers=e["admin"],json={
        "name":"Витрина","quantity":3,"cfo_id":e["office"]["id"],"legal_entity_id":e["le"].id})
    assert edit.status_code==422


def test_bulk_stage_is_atomic_and_role_checked(client,controls):
    e=controls
    requests=[create(client,e),create(client,e)]
    for req in requests:
        assert client.post(f"/api/asset-requests/{req['id']}/submit",headers=e["head"]).status_code==200
        call(client,e,req,"ceo",decision="selection",employee_id=e["person"]["id"])
    first=call(client,e,requests[0],"offers",actor="buyer",expected=201,supplier_name="Тест",model_name="Стол",unit_price="100")
    url=e["o"]+"/asset-requests/workflow/bulk-stage"
    body={"ids":[r["id"] for r in requests],"stage":"offer_review","comment":"Все варианты готовы"}
    assert client.post(url,headers=e["h"],json=body).status_code==403
    assert client.post(url,headers=e["ceo"],json=body).status_code==422
    for req in requests:
        assert client.get(f"/api/asset-requests/{req['id']}",headers=e["h"]).json()["workflow_stage"]=="selection"
    call(client,e,requests[1],"offers",actor="buyer",expected=201,supplier_name="Другой",model_name="Стол",unit_price="200")
    result=client.post(url,headers=e["ceo"],json=body)
    assert result.status_code==200 and result.json()["changed"]==2,result.text
    approved=client.post(url,headers=e["ceo"],json={**body,"stage":"financing"})
    assert approved.status_code==200 and all(r["selected_offer_id"] for r in approved.json()["requests"])
    assert client.post(url,headers=e["ceo"],json={**body,"stage":"legal_review"}).status_code==422
    assert client.post(url,headers=e["admin"],json={**body,"ids":[requests[0]["id"],999999]}).status_code==404
    assert client.post(url,headers=e["admin"],json={**body,"ids":[requests[0]["id"]]*2}).status_code==422
    returned=client.post(url,headers=e["admin"],json={**body,"stage":"selection","comment":"Новый подбор"})
    assert returned.status_code==200 and all(r["selected_offer_id"] is None for r in returned.json()["requests"])


def test_required_supplier_document_and_batch_remainder(client,controls,db):
    e=controls
    req,_=ordered(client,e,db,quantity=3)
    url=f"/api/asset-requests/{req['id']}/receive"
    body=receive_body(e,quantity=2)
    assert client.post(url,headers=e["h"],json=body).status_code==422
    assert not list(db.scalars(select(AssetReceipt).where(AssetReceipt.request_id==req["id"])))
    doc=document(client,e,req)
    assert client.post(url,headers=e["h"],json={**body,"supplier_document_id":doc,"document_number":""}).status_code==422
    assert client.post(url,headers=e["h"],json={**body,"supplier_document_id":doc,"document_date":None}).status_code==422
    received=client.post(url,headers=e["h"],json={**body,"supplier_document_id":doc})
    assert received.status_code==200,received.text
    received=received.json()
    assert received["received_quantity"]==2 and received["status"]=="delivered"
    receipt=received["receipts"][0]
    assert len(receipt["numbers"])==1 and receipt["document_number"]=="УПД-15" and receipt["supplier_document_name"]=="УПД-тест.pdf"
    item=db.scalar(select(AssetItem).where(AssetItem.receipt_id==receipt["id"]))
    assert item.quantity==2 and str(item.purchase_price)=="100.50"
    assert client.get(f"/api/asset-request-documents/{doc}",headers=e["admin"]).content==b"%PDF-test-supplier"
    assert client.post(url,headers=e["h"],json={**body,"supplier_document_id":doc}).status_code==422
    call(client,e,req,"return",actor="admin",expected=422,stage="ordered",comment="Есть приёмка")
    final=client.post(url,headers=e["h"],json={**body,"supplier_document_id":doc,"quantity":1})
    assert final.status_code==200 and final.json()["received_quantity"]==3 and final.json()["workflow_stage"]=="received",final.text
    items=list(db.scalars(select(AssetItem).join(AssetReceipt,AssetReceipt.id==AssetItem.receipt_id).where(AssetReceipt.request_id==req["id"])))
    assert sorted(i.quantity for i in items)==[1,2]
    # Учёт партии учитывает все единицы и не теряет стоимость.
    account=client.post(e["o"]+"/asset-items/account",headers=e["h"],json={"ids":[item.id],"kind":"fixed_asset",
        "on_date":"2027-01-15","counterparty_id":e["cp"]["id"],"contract_id":e["contract"]["id"],"useful_life_months":60})
    assert account.status_code==200,account.text
    assert db.get(FixedAsset,account.json()[0]["fixed_asset_id"]).cost==item.purchase_price*2
    assert client.delete(f"/api/asset-receipts/{receipt['id']}",headers=e["admin"]).status_code==422


def test_supplier_file_must_belong_to_request(client,controls,db):
    e=controls
    first,_=ordered(client,e,db)
    second,_=ordered(client,e,db)
    doc=document(client,e,first)
    assert client.post(f"/api/asset-requests/{second['id']}/receive",headers=e["h"],json=receive_body(e,doc)).status_code==422
    assert client.post(f"/api/asset-requests/{first['id']}/workflow/files",headers=e["stranger"],
        params={"kind":"supply","filename":"чужой.pdf"},content=b"%PDF").status_code==404


def test_filters_project_subproject_responsible_and_contract(client,controls,db):
    e=controls
    root=e["post"]("investment-projects",{"name":"Развитие","cfo_id":e["office"]["id"]})
    sub=e["post"]("investment-projects",{"name":"Мебель","cfo_id":e["office"]["id"],"parent_id":root["id"]})
    other=e["post"]("investment-projects",{"name":"Другой проект","cfo_id":e["office"]["id"]})
    records=[create(client,e) for _ in range(3)]
    for n,project in enumerate([root,sub,other]):
        stored=db.get(AssetRequest,records[n]["id"])
        stored.project_id,stored.cost_kind=project["id"],"invest"
        if n==0:stored.procurement_employee_id=e["person"]["id"]
        if n==1:stored.employee_id,stored.contract_id=e["person"]["id"],e["contract"]["id"]
    db.commit()
    def ids(**params):
        r=client.get(e["o"]+"/asset-requests",headers=e["h"],params=params)
        assert r.status_code==200,r.text
        return {x["id"] for x in r.json()}
    assert ids(project_id=root["id"])=={r["id"] for r in records[:2]}
    assert ids(project_id=root["id"],subproject_id=sub["id"],responsible_id=e["person"]["id"],contract_id=e["contract"]["id"])=={records[1]["id"]}
    assert ids(responsible_id=e["person"]["id"])=={r["id"] for r in records[:2]}
    assert client.get(e["o"]+"/asset-requests",headers=e["h"],params={"project_id":other["id"],"subproject_id":sub["id"]}).status_code==422
    for key in ("responsible_id","contract_id","subproject_id"):
        assert client.get(e["o"]+"/asset-requests",headers=e["h"],params={key:999999}).status_code==404
