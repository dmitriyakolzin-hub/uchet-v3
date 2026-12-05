"""Аренда из журнала (docs/TZ.md, раздел 36, «Детали 28.11»): регламентные операции и периодические платежи
по начислениям аренды, повтор, права."""

import datetime as dt

from tests.test_closing import env, operation  # noqa: F401


def months_ago(n: int, day: int) -> str:
    today = dt.date.today()
    m = today.month - 1 - n
    return dt.date(today.year + m // 12, m % 12 + 1, day).isoformat()


def pay(client, env, ba, day, amount):
    accounts = {a["code"]: a for a in client.get("/api/accounts", headers=env["h"]).json()}
    credit = {k: v for k, v in {"bank_account": ba["id"], "cash_flow_item": env["art"]["Оплата поставщикам"]}.items()
              if k in accounts["51"]["analytics"]}
    resp = client.post(f"{env['o']}/operations?post=true", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": day, "article_id": env["art"]["Оплата поставщикам"], "description": "оплата аренды",
        "postings": [{"debit_account_id": env["acc"]["60.01"], "credit_account_id": env["acc"]["51"], "amount": amount,
                      "debit": {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}, "credit": credit}]})
    assert resp.status_code == 201, resp.text


def test_rent_from_journal(client, env, db):
    from app.models import Bank, Currency

    bank = Bank(bic="044525999", name="Банк А")
    db.add(bank)
    db.commit()
    rub = db.query(Currency).filter_by(code="RUB").one()
    ba = env["post"]("bank-accounts", {"legal_entity_id": env["le"].id, "bank_id": bank.id, "currency_id": rub.id,
                                       "number": "40702810000000000555", "name": "Основной"})
    # начисления аренды в конце трёх прошлых месяцев (по 50 000) и оплаты 7-го числа
    for n in (3, 2, 1):
        operation(client, env, months_ago(n, 28))
        pay(client, env, ba, months_ago(n, 7), "50000")

    url = f"{env['o']}/rent-from-journal"
    assert client.get(url, headers=env["ceo"]).status_code == 403
    assert client.get(url, headers=env["other"]).status_code == 404
    resp = client.get(url, headers=env["h"])
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert len(data["rules"]) == 1 and len(data["payments"]) == 1
    rule, payment = data["rules"][0], data["payments"][0]
    assert rule["name"] == "Аренда · Арендодатель · № 1"
    assert (rule["last_amount"], rule["months"], rule["day"], rule["existing_id"]) == ("50000.00", 3, 31, None)
    last = dt.date.fromisoformat(months_ago(1, 1))
    assert rule["valid_from"] == dt.date(last.year + last.month // 12, last.month % 12 + 1, 1).isoformat()
    assert (payment["amount"], payment["day"], payment["bank_account_id"]) == ("50000.00", 7, ba["id"])
    assert payment["article_id"] == env["art"]["Оплата поставщикам"] and payment["cfo_id"] == env["office"]["id"]

    resp = client.post(url, headers=env["h"], json={"rules": [rule["key"]], "payments": [payment["key"]]})
    assert resp.status_code == 201, resp.text
    assert resp.json() == {"rules": 1, "payments": 1}
    rules = client.get(f"{env['o']}/routines", headers=env["h"]).json()
    made = next(r for r in rules if r["name"] == rule["name"])
    assert made["day"] == 31 and made["post"] is False
    terms = client.get(f"/api/contracts/{env['contract']['id']}/payments", headers=env["h"]).json()
    assert len(terms) == 1 and terms[0]["amount"] == "50000.00" and terms[0]["day"] == 7
    # заявки периодического платежа появились в календаре
    periodic = client.get(f"{env['o']}/periodic-payments", headers=env["h"]).json()
    assert any(m["request_id"] for p in periodic for m in p["months"])

    # повторно — «уже есть», завести нельзя
    again = client.get(url, headers=env["h"]).json()
    assert again["rules"][0]["existing_id"] == made["id"] and again["payments"][0]["existing_id"] == terms[0]["id"]
    assert client.post(url, headers=env["h"], json={"rules": [rule["key"]]}).status_code == 422
    assert client.post(url, headers=env["h"], json={"payments": [payment["key"]]}).status_code == 422
    assert client.post(url, headers=env["h"], json={"rules": ["rule:0:0:0:0"]}).status_code == 404

    # регламентная операция выполняется: в следующем месяце — черновик начисления 50 000
    month = dt.date.fromisoformat(rule["valid_from"])
    resp = client.post(f"{env['o']}/routine-runs", headers=env["h"], json={"year": month.year, "month": month.month})
    assert resp.status_code == 200, resp.text
    run = next(r for r in resp.json() if r["rule_id"] == made["id"])
    assert run["operation_id"], run
