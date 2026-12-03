"""«Модель года» (docs/TZ.md, раздел 36, «Детали 28.3»): ОПиУ и ДДС плана деревом, остаток денег с кассовым
разрывом, долг по графикам на конец месяца, Excel, права."""

from tests.test_closing import env  # noqa: F401
from tests.test_debts import budget, loan


def test_year_model(client, env):
    version = budget(client, env)
    s = loan(client, env).json()
    client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=[
        {"pay_date": "2026-11-20", "draw": "300000"},
        {"pay_date": "2027-01-20", "principal": "100000", "interest": "3000"},
        {"pay_date": "2027-02-20", "principal": "100000", "interest": "2000"}])
    client.post(f"/api/budget-versions/{version['id']}/debt-plan", headers=env["h"], json={})
    # ручной план: аренда 50 000 в январе (ОПиУ, ЦФО «Офис»)
    client.put(f"/api/budget-versions/{version['id']}/cells", headers=env["h"], json={
        "kind": "pl", "cfo_id": env["office"]["id"], "cells": [{"article_id": env["art"]["Аренда"], "month": 1, "amount": "50000"}]})

    assert client.get(f"/api/budget-versions/{version['id']}/model", headers=env["head"]).status_code == 403
    resp = client.get(f"/api/budget-versions/{version['id']}/model", headers=env["h"])
    assert resp.status_code == 200, resp.text
    data = resp.json()
    rows = {r["key"]: r for r in data["rows"]}
    assert [c["key"] for c in data["columns"]][:2] == ["2027-01", "2027-02"] and data["columns"][-1]["key"] == "total"
    # ОПиУ: чистая прибыль = −аренда − проценты
    assert rows["pl"]["values"]["2027-01"] == "-53000.00" and rows["pl:net"]["parent"] == "pl"
    rent = next(r for r in data["rows"] if r["parent"] and r["parent"].startswith("pl:") and r["title"].endswith("Аренда"))
    assert rent["values"]["2027-01"] == "-50000.00" and rows[rent["parent"]]["kind"] == "section"
    # ДДС: финансовая деятельность — выплаты погашения и процентов
    fin = rows["cf:act:financing"]
    assert fin["parent"] == "cf" and fin["values"]["2027-01"] == "-103000.00"
    assert any(r["parent"] == "cf:act:financing" and r["kind"] == "group" for r in data["rows"])
    # деньги: фактического остатка нет — разрыв с января
    assert rows["cash:closing"]["values"]["2027-02"] == "-205000.00"
    assert rows["cash:closing"]["negative"][:2] == ["2027-01", "2027-02"]
    # долг по графику на конец месяца
    assert rows["debt"]["values"]["2027-01"] == "200000.00" and rows["debt"]["values"]["2027-12"] == "100000.00"
    assert rows[f"debt:{s['id']}:interest"]["values"]["total"] == "5000.00"
    xlsx = client.get(f"/api/budget-versions/{version['id']}/model.xlsx", headers=env["h"])
    assert xlsx.status_code == 200 and xlsx.content[:2] == b"PK"
