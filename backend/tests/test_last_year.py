"""План года «по прошлому году» (docs/TZ.md, раздел 36, «Детали 28.2»): факт того же месяца × рост по группе,
заполненные ячейки и ячейки графиков не меняются, права."""

from tests.test_closing import env, operation  # noqa: F401
from tests.test_debts import budget


def rows(client, env, version, kind="pl"):
    params = {"kind": kind} | ({"cfo_id": env["office"]["id"]} if kind == "pl" else {})
    return client.get(f"/api/budget-versions/{version['id']}/grid", headers=env["h"], params=params).json()["rows"]


def test_last_year_with_growth(client, env):
    operation(client, env, "2026-01-15")  # аренда 50 000 — январь
    operation(client, env, "2026-03-10")
    operation(client, env, "2026-03-20")  # март — 100 000
    version = budget(client, env)
    rent = next(r for r in rows(client, env, version) if r["article_id"] == env["art"]["Аренда"])
    # март уже введён руками — не трогается
    client.put(f"/api/budget-versions/{version['id']}/cells", headers=env["h"], json={
        "kind": "pl", "cfo_id": env["office"]["id"], "cells": [{"article_id": env["art"]["Аренда"], "month": 3, "amount": "1"}]})
    url = f"/api/budget-versions/{version['id']}/last-year"
    body = {"kind": "pl", "cfo_id": env["office"]["id"], "growth": {rent["group"]: "10"}, "default_growth": "0"}
    assert client.post(url, headers=env["ceo"], json=body).status_code == 403
    assert client.post(url, headers=env["h"], json={**body, "cfo_id": None}).status_code == 422  # ОПиУ — по ЦФО
    resp = client.post(url, headers=env["h"], json=body)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert result["filled"] == 1 and result["kept"] >= 1 and set(result["no_base"]) <= {12}
    rent = next(r for r in rows(client, env, version) if r["article_id"] == env["art"]["Аренда"] and not r.get("auto"))
    assert rent["values"] == {"2027-01": "55000.00", "2027-03": "1.00"}
    # повтор ничего не меняет: всё уже заполнено
    assert client.post(url, headers=env["h"], json=body).json()["filled"] == 0
    # ДДС: оплаты нет — заполнять нечего
    assert client.post(url, headers=env["h"], json={"kind": "cf"}).json()["filled"] == 0
