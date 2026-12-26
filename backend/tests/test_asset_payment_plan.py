"""Планирование и разнесение банковской оплаты: только вымышленные данные."""
from decimal import Decimal

from sqlalchemy import select

from app.models import Account, Operation, PaymentRequest
from tests.test_asset_procurement import procurement, to_finance, call, financing  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401
from tests.test_closing import env as closing_env  # noqa: F401


def ordered(client, e, plan=None):
    req, _, _ = to_finance(client, e)
    data=financing(e)
    if plan is not None:
        data["payment_plan"]=plan
        data["pay_date"]=None
    call(client,e,req,"finance",actor="h",**data)
    result=call(client,e,req,"legal-approve",actor="lawyer",contract_id=e["contract"]["id"],comment="Проверено")
    return result


def test_installments_and_protected_paid_row(client, procurement, db):
    e=procurement
    req=ordered(client,e,[{"pay_date":"2027-01-15","amount":"100.50","comment":"Аванс"},
                          {"pay_date":"2027-02-15","amount":"100.50","comment":"Расчёт"}])
    assert [p["amount"] for p in req["payments"]]==["100.50","100.50"]
    assert req["pay_date"]=="2027-01-15"
    assert req["payment_plan"][1]["pay_date"]=="2027-02-15"
    pay=req["payments"][0]
    assert client.post(f"/api/payment-requests/{pay['id']}/pay",headers=e["h"],json={"paid_on":"2027-01-15"}).status_code==200
    plans=req["payment_plan"]
    plan=[{**p,"amount":"120.50" if n==0 else "80.50"} for n,p in enumerate(plans)]
    endpoint=f"/api/asset-requests/{req['id']}/workflow/planning"
    r=client.post(endpoint,headers=e["h"],json={"expected_on":"2027-02-01","payment_plan":plan})
    assert r.status_code==422 and "Оплаченную" in r.text
    plan=[{**p,"pay_date":p["pay_date"] if n==0 else "2027-03-01"} for n,p in enumerate(plans)]
    r=client.post(endpoint,headers=e["h"],json={"expected_on":"2027-02-01","payment_plan":plan})
    assert r.status_code==200,r.text
    assert r.json()["expected_on"]=="2027-02-01" and r.json()["payments"][0]["id"]==pay["id"]
    assert r.json()["payments"][1]["pay_date"]=="2027-03-01"
    assert db.get(PaymentRequest,pay["id"]).status=="paid"
    assert client.post(endpoint,headers=e["buyer"],json={"expected_on":"2027-01-01"}).status_code==403
    unpaid=r.json()["payments"][1]
    moved=client.post(f"/api/payment-requests/{unpaid['id']}/move",headers=e["h"],json={"pay_date":"2027-03-15"})
    assert moved.status_code==200,moved.text
    view=client.get(f"/api/asset-requests/{req['id']}",headers=e["h"]).json()
    assert view["payment_plan"][1]["pay_date"]=="2027-03-15"
    assert client.post(f"/api/payment-requests/{unpaid['id']}/amount",headers=e["h"],json={"amount":"5"}).status_code==422


def test_plan_total_and_foreign_row(client, procurement):
    e=procurement
    req,_,_=to_finance(client,e)
    data={**financing(e),"payment_plan":[{"pay_date":"2027-01-01","amount":"200"}]}
    call(client,e,req,"finance",actor="h",expected=422,**data)
    data["payment_plan"][0]["amount"]="201"
    data["payment_plan"][0]["id"]=999999
    call(client,e,req,"finance",actor="h",expected=422,**data)
    data["payment_plan"][0].pop("id")
    call(client,e,req,"finance",actor="h",**data)


def bank_operation(client,e,db,amount="201"):
    accounts={a.code:a.id for a in db.scalars(select(Account))}
    body={"legal_entity_id":e["le"].id,"op_date":"2026-12-24","description":"Общая оплата имущества",
          "article_id":e["art"]["Оплата поставщикам"],"postings":[{
            "debit_account_id":accounts["60.01"],"credit_account_id":accounts["51"],"amount":amount,
            "debit":{"counterparty":e["cp"]["id"],"contract":e["contract"]["id"]},
            "credit":{"bank_account":e["bank_acc"]["id"],"cash_flow_item":e["art"]["Оплата поставщикам"]}}]}
    r=client.post(e["o"]+"/operations?post=true",headers=e["h"],json=body)
    assert r.status_code==201,r.text
    return r.json()


def test_one_bank_payment_for_several_requests(client,procurement,db):
    e=procurement
    first,second=ordered(client,e),ordered(client,e)
    op=bank_operation(client,e,db)
    for r in (first,second):
        moved=client.post(f"/api/payment-requests/{r['payments'][0]['id']}/move",headers=e["h"],json={
            "pay_date":r["pay_date"],"bank_account_id":e["bank_acc"]["id"]})
        assert moved.status_code==200,moved.text
    url=e["o"]+"/asset-payment-allocation"
    preview=client.get(url,headers=e["h"],params={"operation_number":op["number"]})
    assert preview.status_code==200,preview.text
    parts=[{"plan_id":r["payment_plan"][0]["id"],"amount":"100.50"} for r in (first,second)]
    assert client.post(url,headers=e["buyer"],json={"operation_number":op["number"],"parts":parts}).status_code==403
    result=client.post(url,headers=e["h"],json={"operation_number":op["number"],"parts":parts})
    assert result.status_code==200,result.text
    assert result.json()["allocated"]=="201.00" and result.json()["remaining"]=="0.00"
    db.expire_all()
    pays=list(db.scalars(select(PaymentRequest).where(PaymentRequest.operation_id==op["id"])))
    assert len(pays)==2 and sum(p.amount for p in pays)==Decimal("201")
    assert {p.asset_request_id for p in pays}=={first["id"],second["id"]}
    assert all(p.status=="paid" for p in pays)
    assert all(p.bank_account_id==e["bank_acc"]["id"] for p in pays)
    assert db.scalar(select(Operation.id).where(Operation.id!=op["id"])) is None  # новых проводок нет
    duplicate=client.post(url,headers=e["h"],json={"operation_number":op["number"],"parts":parts})
    assert duplicate.status_code==422 and "остаток" in duplicate.text
    for r in (first,second):
        detail=client.get(f"/api/asset-requests/{r['id']}",headers=e["h"]).json()
        assert sum(Decimal(p["amount"]) for p in detail["payment_plan"])==Decimal("201")
        assert sorted(p["status"] for p in detail["payments"])==["approved","paid"]


def test_allocation_rolls_back_all_parts_on_wrong_supplier(client,procurement,db):
    e=procurement
    first,second=ordered(client,e),ordered(client,e)
    op=bank_operation(client,e,db)
    other=e["post"]("counterparties",{"name":"Иной поставщик","kind":"person"})
    db.get(PaymentRequest,second["payments"][0]["id"]).counterparty_id=other["id"]
    db.commit()
    result=client.post(e["o"]+"/asset-payment-allocation",headers=e["h"],json={"operation_number":op["number"],
        "parts":[{"plan_id":r["payment_plan"][0]["id"],"amount":"100.50"} for r in (first,second)]})
    assert result.status_code==422 and "поставщик" in result.text
    db.expire_all()
    assert list(db.scalars(select(PaymentRequest).where(PaymentRequest.operation_id==op["id"])))==[]
    pay=db.get(PaymentRequest,first["payments"][0]["id"])
    assert pay.status=="approved" and pay.amount==Decimal("201")
