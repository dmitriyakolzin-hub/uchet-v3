"""Даты оплаты из платёжного календаря (docs/TZ.md, раздел 37, «Детали 29.7»). Данные вымышленные."""

from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401
from tests.test_suppliers import days, workbook


def d(n):
    return days(n).strftime("%d.%m.%Y")


def test_calendar_paid(client, env, db):
    o, h = env["o"], env["h"]
    other = env["post"]("counterparties", {"name": "Молочный двор", "kind": "legal", "inn": "7703333333"})

    def add(number, n, amount, cp=None, kind="invoice"):
        resp = client.post(f"{o}/supplier-invoices", headers=h, json={
            "legal_entity_id": env["le"].id, "counterparty_id": cp or env["cp"]["id"], "kind": kind,
            "number": number, "doc_date": days(n).isoformat(), "amount": amount})
        assert resp.status_code == 201, resp.text
        return resp.json()["id"]

    ids = {
        "ok": add("101", -40, "1000"),
        "amount": add("102", -35, "2000"),
        "twin_a": add("103", -30, "500"),  # тот же № и дата у двух поставщиков — решает контрагент
        "twin_b": add("103", -30, "700", cp=other["id"]),
        "similar": add("104", -25, "800"),
        "planned": add("105", -20, "900"),
        "advance": add("7", -45, "300", kind="advance"),
        "open": add("106", -3, "400"),
        "future": add("107", -2, "600"),
    }
    pay = client.post(f"{o}/supplier-payments", headers=h, json={
        "legal_entity_id": env["le"].id, "counterparty_id": env["cp"]["id"], "pay_date": days(1).isoformat(),
        "amount": "900", "invoice_ids": [ids["planned"]]})
    assert pay.status_code == 201, pay.text

    raw = workbook([
        ["Приходная накладная", d(-40), "101", 1000, "Арендодатель", None, days(-30)],
        ["Приходная накладная", d(-35), 102, 1990, "ООО «Арендодатель»", None, d(-20)],
        ["Приходная накладная", d(-30), "103", 700, "Молочный двор", None, days(-10)],
        ["Приходная накладная", d(-24), "104", 800, "Арендодатель", None, days(-10)],  # дата документа другая
        ["Приходная накладная", d(-20), "105", 900, "Арендодатель", None, days(-5)],
        ["аванс ", days(-45), "7", 300, "Арендодатель", None, days(-44)],
        ["Приходная накладная", d(-3), "106", 400, "Арендодатель", None, None],
        ["Приходная накладная", d(-2), "107", 600, "Арендодатель", None, days(3)],
        ["Приходная накладная", d(-90), "999", 100, "Арендодатель", None, days(-80)],
        ["Приходная накладная", d(-40), "101", 1000, "Арендодатель", None, days(-30)],
        ["Корректировка", d(-10), "5", 10, "Арендодатель", None, days(-9)],
    ])
    url = f"{o}/supplier-invoices/calendar-paid"
    params = {"legal_entity_id": env["le"].id}
    ct = {"Content-Type": "application/octet-stream"}
    assert client.post(f"{url}/preview", params=params, headers={**env["ceo"], **ct}, content=raw).status_code == 403
    resp = client.post(f"{url}/preview", params=params, headers={**h, **ct}, content=raw)
    assert resp.status_code == 200, resp.text
    lines = resp.json()["lines"]
    got = [(x["number"], x["status"], x["invoice_id"], x["checked"]) for x in lines]
    assert got == [
        ("101", "ok", ids["ok"], True),
        ("102", "amount", ids["amount"], True),
        ("103", "ok", ids["twin_b"], True),
        ("104", "similar", ids["similar"], False),
        ("105", "paid", ids["planned"], False),
        ("7", "ok", ids["advance"], True),
        ("106", "no_date", ids["open"], False),
        ("107", "future", ids["future"], False),
        ("999", "not_found", None, False),
        ("101", "repeat", ids["ok"], False),
        ("5", "skipped", None, False),
    ], got
    assert resp.json()["counts"]["ok"] == 3 and lines[4]["note"] == "Остаток уже в заявках на оплату"
    assert lines[1]["invoice_amount"] == "2000.00" and lines[1]["amount"] == "1990.00"

    # отмечаем найденные и «похожую»; у каждой — своя дата
    chosen = [x for x in lines if x["checked"] or x["status"] == "similar"]
    body = {"items": [{"invoice_id": x["invoice_id"], "paid_on": x["paid_on"]} for x in chosen]}
    assert client.post(url, headers=env["ceo"], json=body).status_code == 403
    r = client.post(url, headers=h, json=body)
    assert r.status_code == 200, r.text
    assert (r.json()["invoices"], r.json()["amount"]) == (5, "4800.00")
    future = {"items": [{"invoice_id": ids["future"], "paid_on": days(3).isoformat()}]}
    assert client.post(url, headers=h, json=future).status_code == 422

    data = client.get(f"{o}/supplier-invoices", headers=h, params={"open_only": False}).json()
    by = {i["id"]: i for g in data["groups"] for i in g["invoices"]}
    assert by[ids["ok"]]["paid_manually_on"] == days(-30).isoformat()
    assert by[ids["amount"]]["paid_manually_on"] == days(-20).isoformat() and by[ids["amount"]]["remaining"] == "0.00"
    assert by[ids["twin_a"]]["paid"] == "0.00" and by[ids["twin_b"]]["paid"] == "700.00"
    assert by[ids["open"]]["paid"] == "0.00" and by[ids["future"]]["paid"] == "0.00"

    # повторная проверка: найденные уже оплачены
    again = client.post(f"{url}/preview", params=params, headers={**h, **ct}, content=raw).json()
    assert again["counts"].get("ok", 0) == 0 and again["counts"]["paid"] >= 5
    other_org = client.post(f"{url}/preview", params={"legal_entity_id": 999999}, headers={**h, **ct}, content=raw)
    assert other_org.status_code == 422


def test_paid_date_only_director(client, env, db, make_user, headers_for):
    """Дата оплаты вручную и все ручные отметки — только финансовый директор и администратор («Детали 29.8»)."""
    from app.models import Membership

    o, h = env["o"], env["h"]
    fm = make_user(login="fm")
    db.add(Membership(user_id=fm.id, organization_id=env["org"].id, role="finance_manager"))
    db.commit()
    h_fm = headers_for(fm)
    resp = client.post(f"{o}/supplier-invoices", headers=h, json={
        "legal_entity_id": env["le"].id, "counterparty_id": env["cp"]["id"], "number": "Д-1",
        "doc_date": days(-10).isoformat(), "amount": "1500"})
    inv = resp.json()["id"]
    url = f"/api/supplier-invoices/{inv}/paid-date"

    # финансовый менеджер: ни новой кнопки, ни прежних массовых отметок
    assert client.post(url, headers=h_fm, json={"paid_on": days(-1).isoformat()}).status_code == 403
    assert client.post(f"{o}/supplier-invoices/mark-paid", headers=h_fm,
                       json={"paid_on": days(0).isoformat(), "invoice_ids": [inv]}).status_code == 403
    assert client.post(f"{o}/supplier-invoices/unmark-paid", headers=h_fm, json={"invoice_ids": [inv]}).status_code == 403
    assert client.post(f"{o}/supplier-invoices/calendar-paid", headers=h_fm,
                       json={"items": [{"invoice_id": inv, "paid_on": days(-1).isoformat()}]}).status_code == 403
    assert client.post(url, headers=env["other"], json={"paid_on": days(-1).isoformat()}).status_code == 404

    assert client.post(url, headers=h, json={"paid_on": days(1).isoformat()}).status_code == 422  # в будущем
    r = client.post(url, headers=h, json={"paid_on": days(-5).isoformat()})
    assert r.status_code == 200 and (r.json()["invoices"], r.json()["amount"]) == (1, "1500.00"), r.text
    r = client.post(url, headers=h, json={"paid_on": days(-3).isoformat()})  # уже отмечена — меняется дата
    assert r.status_code == 200 and r.json()["amount"] == "0.00"
    data = client.get(f"{o}/supplier-invoices", headers=h, params={"open_only": False}).json()
    row = next(i for g in data["groups"] for i in g["invoices"] if i["id"] == inv)
    assert (row["paid_manually"], row["paid_manually_on"]) == ("1500.00", days(-3).isoformat())

    assert client.post(f"{o}/supplier-invoices/unmark-paid", headers=h, json={"invoice_ids": [inv]}).status_code == 200
    events = client.get(f"/api/supplier-invoices/{inv}/events", headers=h_fm)  # историю видит и менеджер
    assert events.status_code == 200, events.text
    assert [e["action"] for e in events.json()] == ["marked", "date", "unmarked"]
    assert events.json()[1]["details"] == f"дата оплаты {days(-5):%d.%m.%Y} → {days(-3):%d.%m.%Y}"
    assert "1 500,00" in events.json()[0]["details"] and events.json()[0]["user_name"] is not None
    assert client.get(f"/api/supplier-invoices/{inv}/events", headers=env["ceo"]).status_code == 403
