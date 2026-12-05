"""Кредиты и лизинг из журнала (docs/TZ.md, раздел 36, «Детали 28.10»): поиск групп, прогноз, заведение графика,
«Обновить факт», права."""

import datetime as dt

from tests.test_closing import env  # noqa: F401


def months_ago(n: int, day: int = 10) -> str:
    today = dt.date.today()
    m = today.month - 1 - n
    return dt.date(today.year + m // 12, m % 12 + 1, day).isoformat()


def setup(client, env, db):
    from app.models import Bank, Currency

    bank = Bank(bic="044525111", name="Банк Т")
    db.add(bank)
    db.commit()
    rub = db.query(Currency).filter_by(code="RUB").one()
    ba = env["post"]("bank-accounts", {"legal_entity_id": env["le"].id, "bank_id": bank.id, "currency_id": rub.id,
                                       "number": "40702810000000000777", "name": "Основной"})
    sber = env["post"]("counterparties", {"name": "Сбербанк", "kind": "legal", "inn": "7707083893"})
    lessor = env["post"]("counterparties", {"name": "Альфа", "kind": "legal", "inn": "7728168971"})
    lease = env["post"]("contracts", {"counterparty_id": lessor["id"], "legal_entity_id": env["le"].id,
                                      "currency_id": rub.id, "kind": "leasing", "number": "Л-5"})
    lease_art = env["post"]("articles", {"name": "Лизинговые платежи", "is_cash_flow": True, "is_pl": False,
                                         "cash_flow_activity": "financing", "cash_flow_direction": "outflow",
                                         "debit_account_id": env["acc"]["76"], "credit_account_id": env["acc"]["51"]})
    return {"ba": ba, "sber": sber, "lessor": lessor, "lease": lease, "lease_art": lease_art}


def money_op(client, env, x, day, debit, credit, amount, article, party, contract=None, money_side="credit"):
    accounts = {a["code"]: a for a in client.get("/api/accounts", headers=env["h"]).json()}

    def analytics(code, own):
        kinds = set(accounts[code]["analytics"])
        if own:  # сторона денег
            return {k: v for k, v in {"bank_account": x["ba"]["id"], "cash_flow_item": article}.items() if k in kinds}
        values = {"counterparty": party, "contract": contract, "cfo": env["office"]["id"]}
        return {k: v for k, v in values.items() if k in kinds and v is not None}

    posting = {"debit_account_id": env["acc"][debit], "credit_account_id": env["acc"][credit], "amount": amount,
               "debit": analytics(debit, money_side == "debit"), "credit": analytics(credit, money_side == "credit")}
    resp = client.post(f"{env['o']}/operations?post=true", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": day, "article_id": article, "description": "т", "postings": [posting]})
    assert resp.status_code == 201, resp.text


def test_debts_from_journal(client, env, db):
    x = setup(client, env, db)
    art = env["art"]
    cp = x["sber"]["id"]
    # кредит: получили 600 000 полгода назад, гасим по 100 000 и платим проценты 1 % от остатка
    money_op(client, env, x, months_ago(6, 5), "51", "66", "600000", art["Получение кредитов и займов"], cp,
             money_side="debit")
    debt = 600000
    for n in (5, 4, 3, 2):
        money_op(client, env, x, months_ago(n), "66", "51", "100000", art["Погашение кредитов и займов"], cp)
        money_op(client, env, x, months_ago(n), "66", "51", str(debt // 100), art["Уплата процентов по кредитам и займам"], cp)
        debt -= 100000
    # лизинг: три платежа по 30 000 по договору Л-5
    for n in (3, 2, 1):
        money_op(client, env, x, months_ago(n, 15), "76", "51", "30000", x["lease_art"]["id"], x["lessor"]["id"],
                 contract=x["lease"]["id"])

    horizon = dt.date(dt.date.today().year + 3, 12, 31).isoformat()
    resp = client.get(f"{env['o']}/debt-schedules/candidates", headers=env["h"], params={"horizon": horizon})
    assert resp.status_code == 200, resp.text
    found = {c["kind"]: c for c in resp.json()}
    loan, leasing = found["loan"], found["leasing"]
    assert loan["name"] == "Кредит Сбербанк" and loan["counterparty_id"] == cp
    assert (loan["total_draw"], loan["total_principal"], loan["balance"]) == ("600000.00", "400000.00", "200000.00")
    assert loan["total_interest"] == str(6000 + 5000 + 4000 + 3000) + ".00"
    assert loan["regular"] == "100000.00" and loan["forecast"] == 2  # остаток 200 000 — два платежа
    assert leasing["name"] == "Лизинг Альфа № Л-5" and leasing["regular"] == "30000.00"
    assert leasing["total_principal"] == "90000.00" and leasing["existing_id"] is None
    assert client.get(f"{env['o']}/debt-schedules/candidates", headers=env["other"]).status_code == 404

    # заводим оба графика; статьи подобраны по факту
    resp = client.post(f"{env['o']}/debt-schedules/from-journal", headers=env["ceo"], json={"keys": [loan["key"]]})
    assert resp.status_code == 403
    resp = client.post(f"{env['o']}/debt-schedules/from-journal", headers=env["h"],
                       json={"keys": [loan["key"], leasing["key"]], "horizon": horizon})
    assert resp.status_code == 201, resp.text
    made = {s["kind"]: s for s in resp.json()}
    s_loan = client.get(f"/api/debt-schedules/{made['loan']['id']}", headers=env["h"]).json()
    assert s_loan["principal_article_id"] == art["Погашение кредитов и займов"]
    assert s_loan["interest_article_id"] == art["Уплата процентов по кредитам и займам"]
    assert s_loan["pl_article_id"] == art["Проценты по кредитам и займам"]
    assert s_loan["total_principal"] == "600000.00" and s_loan["debt_today"] == "200000.00"
    future = [ln for ln in s_loan["lines"] if ln["pay_date"] > dt.date.today().isoformat()]
    assert [ln["principal"] for ln in future] == ["100000.00", "100000.00"]
    assert future[0]["interest"] == "2000.00"  # 1 % от 200 000
    assert future[-1]["balance"] == "0.00"
    s_lease = client.get(f"/api/debt-schedules/{made['leasing']['id']}", headers=env["h"]).json()
    assert s_lease["principal_article_id"] == x["lease_art"]["id"] and s_lease["contract_id"] == x["lease"]["id"]
    assert all(ln["principal"] == "30000.00" for ln in s_lease["lines"])
    # повторно не заводится; в списке видно, что график уже есть
    again = client.post(f"{env['o']}/debt-schedules/from-journal", headers=env["h"], json={"keys": [loan["key"]]})
    assert again.status_code == 422
    listed = {c["kind"]: c for c in client.get(f"{env['o']}/debt-schedules/candidates", headers=env["h"]).json()}
    assert listed["loan"]["existing_id"] == made["loan"]["id"]

    # правим будущую строку руками, добавляется новый платёж в журнале — «Обновить факт» берёт факт, будущее не трогает
    lines = s_lease["lines"]
    last = lines[-1]
    last["principal"] = "31000"
    assert client.put(f"/api/debt-schedules/{s_lease['id']}/lines", headers=env["h"], json=lines).status_code == 200
    money_op(client, env, x, dt.date.today().isoformat(), "76", "51", "29000", x["lease_art"]["id"], x["lessor"]["id"],
             contract=x["lease"]["id"])
    resp = client.post(f"/api/debt-schedules/{s_lease['id']}/refresh-facts", headers=env["h"])
    assert resp.status_code == 200, resp.text
    lines = resp.json()["lines"]
    assert any(ln["pay_date"] == dt.date.today().isoformat() and ln["principal"] == "29000.00" for ln in lines)
    assert lines[-1]["principal"] == "31000.00"
