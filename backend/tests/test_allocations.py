"""Распределения в закрытии периода (docs/TZ.md, раздел 35, «Детали 27.3»): сумма по доле базы, процент от базы,
выручка как база, повтор заменяет прежнее, отмена, закрытый период, права."""

from tests.test_management_report import money_line
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401

MARCH = {"year": 2026, "month": 3}


def post_op(client, env, *postings, day="2026-03-10"):
    resp = client.post(f"{env['o']}/operations?post=true", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": day, "postings": list(postings)})
    assert resp.status_code == 201, resp.text
    return resp.json()


def rule(client, env, **fields):
    body = {"name": "Страховые", "method": "share", "base_article_ids": [env["art"]["Связь и IT"]],
            "article_id": env["art"]["Страховые взносы с оплаты труда"], "credit_account_id": env["acc"]["69"], **fields}
    return client.post(f"{env['o']}/allocation-rules", headers=env["h"], json=body)


def test_share_and_percent(client, env):
    office, shop = env["office"]["id"], env["shop"]["id"]
    sale = {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}
    it = env["art"]["Связь и IT"]
    post_op(client, env, money_line(env, "26", "60.01", "3000", {"cfo": office, "pl_item": it}, sale),
            money_line(env, "26", "60.01", "1000", {"cfo": shop, "pl_item": it}, sale))
    post_op(client, env, money_line(env, "26", "60.01", "999", {"cfo": office, "pl_item": it}, sale), day="2026-04-02")

    assert rule(client, env, method="percent").status_code == 422  # процента нет
    assert rule(client, env, article_id=env["art"]["Связь и IT"], base_article_ids=[env["art"]["Уплата страховых взносов"]]
                ).status_code == 422  # база — не статья ОПиУ
    assert client.post(f"{env['o']}/allocation-rules", headers=env["ceo"], json={}).status_code in (403, 422)
    resp = rule(client, env)
    assert resp.status_code == 201, resp.text
    share = resp.json()

    state = client.get(f"{env['o']}/allocations", headers=env["h"], params=MARCH).json()
    row = next(r for r in state if r["rule_id"] == share["id"])
    assert row["base"] == "4000.00" and row["done"] is None
    run = {"rule_id": share["id"], "legal_entity_id": env["le"].id, **MARCH}
    parts = client.post("/api/allocations/preview", headers=env["h"], json={**run, "total": "1000"}).json()
    assert [(p["cfo_id"], p["base"], p["amount"]) for p in parts] == [(office, "3000.00", "750.00"), (shop, "1000.00", "250.00")]
    assert client.post("/api/allocations", headers=env["h"], json=run).status_code == 422  # нет суммы
    assert client.post("/api/allocations", headers=env["ceo"], json={**run, "total": "1000"}).status_code == 403
    done = client.post("/api/allocations", headers=env["h"], json={**run, "total": "1000"})
    assert done.status_code == 200, done.text
    op = client.get(f"/api/operations/{done.json()['operation_ids'][0]}", headers=env["h"]).json()
    assert op["status"] == "posted" and op["op_date"] == "2026-03-31"
    assert sorted((p["debit"]["cfo"], p["amount"]) for p in op["postings"]) == sorted([(office, "750.00"), (shop, "250.00")])
    # повтор заменяет прежнее: одна операция на 1 200
    again = client.post("/api/allocations", headers=env["h"], json={**run, "total": "1200"}).json()
    assert again["amount"] == "1200.00"
    assert client.get(f"/api/operations/{done.json()['operation_ids'][0]}", headers=env["h"]).status_code == 404
    row = next(r for r in client.get(f"{env['o']}/allocations", headers=env["h"], params=MARCH).json()
               if r["rule_id"] == share["id"])
    assert row["done"] == "1200.00" and row["operation_numbers"] == again["operation_numbers"]
    # база не включает само распределение и закрытие месяца
    assert row["base"] == "4000.00"

    # процент от базы (отпускные): 10 % от каждого ЦФО
    pct = rule(client, env, name="Отпускные", method="percent", percent="10").json()
    row = next(r for r in client.get(f"{env['o']}/allocations", headers=env["h"], params=MARCH).json()
               if r["rule_id"] == pct["id"])
    assert row["expected"] == "400.00"
    assert client.post("/api/allocations", headers=env["h"], json={**run, "rule_id": pct["id"]}).json()["amount"] == "400.00"

    # отмена; удалить правило с распределениями нельзя
    assert client.delete(f"/api/allocation-rules/{pct['id']}", headers=env["h"]).status_code == 422
    params = {"rule_id": pct["id"], "legal_entity_id": env["le"].id, **MARCH}
    assert client.delete("/api/allocations", headers=env["h"], params=params).status_code == 204
    assert client.delete("/api/allocations", headers=env["h"], params=params).status_code == 404
    assert client.delete(f"/api/allocation-rules/{pct['id']}", headers=env["h"]).status_code == 204

    # закрытый март: повтор распределения запрещён
    assert client.post(f"{env['o']}/closing/close", headers=env["h"], json=MARCH).status_code in (200, 422)
    closed = client.get(f"{env['o']}/closing", headers=env["h"], params=MARCH).json()["closed_through"]
    if closed:
        assert client.post("/api/allocations", headers=env["h"], json={**run, "total": "1000"}).status_code == 422


def test_revenue_base_fixed_debit(client, env):
    """Эквайринг: база — выручка точек (кредит 90.01), дебет — счёт из правила, кредит 62.01 с контрагентом."""
    office, shop = env["office"]["id"], env["shop"]["id"]
    sale = {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}
    revenue = env["art"]["Выручка от продаж"]
    post_op(client, env, money_line(env, "62.01", "90.01", "8000", sale, {"cfo": office, "pl_item": revenue}),
            money_line(env, "62.01", "90.01", "2000", sale, {"cfo": shop, "pl_item": revenue}))
    body = {"name": "Эквайринг", "base_article_ids": [revenue], "debit_account_id": env["acc"]["26"],
            "credit_account_id": env["acc"]["62.01"], "article_id": env["art"]["Прочие управленческие расходы"]}
    assert rule(client, env, **body).status_code == 422  # на 62.01 нужен контрагент
    acq = rule(client, env, **body, credit_counterparty_id=env["cp"]["id"]).json()
    run = {"rule_id": acq["id"], "legal_entity_id": env["le"].id, **MARCH, "total": "150"}
    parts = client.post("/api/allocations/preview", headers=env["h"], json=run).json()
    assert [(p["cfo_id"], p["account_code"], p["amount"]) for p in parts] == [(office, "26", "120.00"), (shop, "26", "30.00")]
    done = client.post("/api/allocations", headers=env["h"], json=run)
    assert done.status_code == 200, done.text
    op = client.get(f"/api/operations/{done.json()['operation_ids'][0]}", headers=env["h"]).json()
    assert {p["credit"]["counterparty"] for p in op["postings"]} == {env["cp"]["id"]}
    # пустая база — ошибка
    empty = {**run, "month": 5}
    assert client.post("/api/allocations", headers=env["h"], json=empty).status_code == 422
