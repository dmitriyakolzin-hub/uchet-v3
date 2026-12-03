"""Графики кредитов и лизинга (docs/TZ.md, раздел 36, «Детали 28.1»): карточка, строки, загрузка из Excel,
«Заложить в план» (ДДС и ОПиУ), пересчёт при изменении графика, удаление, права."""

import io

import openpyxl

from tests.test_closing import env  # noqa: F401


def budget(client, env, year=2027):
    resp = client.post(f"{env['o']}/budgets", headers=env["h"], json={"kind": "year", "year": year})
    assert resp.status_code == 201, resp.text
    return resp.json()["versions"][0]


def loan(client, env, **fields):
    a = env["art"]
    body = {"kind": "loan", "name": "Кредит Сбер", "legal_entity_id": env["le"].id, "counterparty_id": env["cp"]["id"],
            "draw_article_id": a["Получение кредитов и займов"], "principal_article_id": a["Погашение кредитов и займов"],
            "interest_article_id": a["Уплата процентов по кредитам и займам"],
            "pl_article_id": a["Проценты по кредитам и займам"], **fields}
    return client.post(f"{env['o']}/debt-schedules", headers=env["h"], json=body)


def grid_row(client, env, version, kind, name_part, cfo_id=None):
    params = {"kind": kind} | ({"cfo_id": cfo_id} if cfo_id else {})
    rows = client.get(f"/api/budget-versions/{version['id']}/grid", headers=env["h"], params=params).json()["rows"]
    return next((r for r in rows if r.get("debt") and name_part in r["name"]), None)


def xlsx(rows):
    wb = openpyxl.Workbook()
    for r in rows:
        wb.active.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_loan_schedule_into_plan(client, env):
    import datetime as dt

    version = budget(client, env)
    assert loan(client, env, pl_article_id=env["art"]["Получение кредитов и займов"]).status_code == 422  # не ОПиУ
    assert loan(client, env, name="x", contract_id=env["contract"]["id"], counterparty_id=None).status_code == 201
    assert client.post(f"{env['o']}/debt-schedules", headers=env["ceo"], json={}).status_code in (403, 422)
    resp = loan(client, env)
    assert resp.status_code == 201, resp.text
    s = resp.json()

    lines = [{"pay_date": "2026-12-20", "draw": "1000000"},
             {"pay_date": "2027-01-20", "principal": "100000", "interest": "15000"},
             {"pay_date": "2027-02-20", "principal": "100000", "interest": "14000"},
             {"pay_date": "2027-02-25", "interest": "500"}]
    resp = client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=lines)
    assert resp.status_code == 200, resp.text
    detail = resp.json()
    assert [ln["balance"] for ln in detail["lines"]] == ["1000000.00", "900000.00", "800000.00", "800000.00"]
    assert (detail["total_principal"], detail["total_interest"]) == ("200000.00", "29500.00")
    assert client.get(f"/api/debt-schedules/{s['id']}", headers=env["other"]).status_code == 404

    # закладываем в план 2027: ДДС — погашение и проценты, ОПиУ — проценты на ЦФО «Офис» (единственный верхний)
    resp = client.post(f"/api/budget-versions/{version['id']}/debt-plan", headers=env["h"], json={"schedule_ids": [s["id"]]})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"schedules": 1, "cells": 6}
    principal = grid_row(client, env, version, "cf", "Погашение кредитов")
    assert principal["values"] == {"2027-01": "100000.00", "2027-02": "100000.00"}
    assert grid_row(client, env, version, "cf", "Уплата процентов")["values"] == {"2027-01": "15000.00", "2027-02": "14500.00"}
    assert grid_row(client, env, version, "pl", "Проценты по", cfo_id=env["office"]["id"])["values"] == {
        "2027-01": "15000.00", "2027-02": "14500.00"}
    # ручной план той же статьи — рядом, ячейки графика им не перезаписываются
    resp = client.put(f"/api/budget-versions/{version['id']}/cells", headers=env["h"], json={
        "kind": "cf", "cfo_id": None, "cells": [{"article_id": env["art"]["Погашение кредитов и займов"], "month": 1,
                                                  "amount": "7"}]})
    assert resp.status_code == 200, resp.text
    assert grid_row(client, env, version, "cf", "Погашение кредитов")["values"]["2027-01"] == "100000.00"
    assert client.get(f"/api/budget-versions/{version['id']}/debt-plan", headers=env["h"]).json() == {
        "schedule_ids": [s["id"]]}

    # изменили график — его ячейки в черновике пересчитались сами
    lines[1]["principal"] = "120000"
    client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=lines)
    assert grid_row(client, env, version, "cf", "Погашение кредитов")["values"]["2027-01"] == "120000.00"
    # новая версия «на основе» копирует ячейки графика; после утверждения график не удалить
    copy = client.post(f"/api/budgets/{version['budget_id']}/versions", headers=env["h"],
                       json={"name": "Копия", "copy_from_id": version["id"]})
    assert copy.status_code == 201, copy.text
    assert grid_row(client, env, copy.json(), "cf", "Погашение кредитов")["values"]["2027-01"] == "120000.00"
    assert client.post(f"/api/budget-versions/{version['id']}/approve", headers=env["h"]).status_code == 200
    assert client.post(f"/api/budget-versions/{version['id']}/debt-plan", headers=env["h"], json={}).status_code == 422
    assert client.delete(f"/api/debt-schedules/{s['id']}", headers=env["h"]).status_code == 422
    # убрать из черновика-копии и удалить второй график можно
    assert client.delete(f"/api/budget-versions/{copy.json()['id']}/debt-plan", headers=env["h"],
                         params={"schedule_id": s["id"]}).json()["cells"] == 6
    other = client.get(f"{env['o']}/debt-schedules", headers=env["h"]).json()
    assert {x["name"] for x in other} == {"Кредит Сбер", "x"}
    assert dt.date.fromisoformat(other[0]["first_date"] or "2026-12-20")
    x = next(i for i in other if i["name"] == "x")
    assert x["counterparty_id"] == env["cp"]["id"]  # контрагент взят из договора
    assert client.delete(f"/api/debt-schedules/{x['id']}", headers=env["h"]).status_code == 204


def test_leasing_excel_and_vat(client, env):
    version = budget(client, env)
    a = env["art"]
    resp = client.post(f"{env['o']}/debt-schedules", headers=env["h"], json={
        "kind": "leasing", "name": "Лизинг авто", "legal_entity_id": env["le"].id,
        "principal_article_id": a["Оплата поставщикам"], "pl_article_id": a["Аренда"], "vat_rate": "20"})
    assert resp.status_code == 201, resp.text
    s = resp.json()
    raw = xlsx([["График лизинга № 5"], [], ["№", "Дата платежа", "Сумма лизингового платежа, в т.ч. НДС", "Остаток"],
                [1, "15.01.2027", "120 000,00", 0], [2, "15.02.2027", 120000, 0], ["Итого", None, 240000, None]])
    resp = client.post(f"/api/debt-schedules/{s['id']}/lines.xlsx", headers={**env["h"], "Content-Type": "application/octet-stream"},
                       content=raw)
    assert resp.status_code == 200, resp.text
    assert resp.json()["loaded"] == 2 and resp.json()["schedule"]["total_principal"] == "240000.00"
    assert client.post(f"/api/debt-schedules/{s['id']}/lines.xlsx", headers=env["h"],
                       content=xlsx([["что-то"], [1, 2]])).status_code == 422
    resp = client.post(f"/api/budget-versions/{version['id']}/debt-plan", headers=env["h"], json={})
    assert resp.status_code == 200, resp.text
    assert grid_row(client, env, version, "cf", "Оплата поставщикам")["values"] == {
        "2027-01": "120000.00", "2027-02": "120000.00"}
    # ОПиУ — платёж без НДС 20 %
    assert grid_row(client, env, version, "pl", "Аренда", cfo_id=env["office"]["id"])["values"] == {
        "2027-01": "100000.00", "2027-02": "100000.00"}
    # скачать график
    resp = client.get(f"/api/debt-schedules/{s['id']}/lines.xlsx", headers=env["h"])
    assert resp.status_code == 200
    ws = openpyxl.load_workbook(io.BytesIO(resp.content)).active
    assert ws.cell(1, 3).value == "Лизинговый платёж" and ws.max_row == 3
    # без статьи для сумм — понятная ошибка (график заложен в черновик и пересчитывается сразу)
    resp = client.put(f"/api/debt-schedules/{s['id']}", headers=env["h"], json={
        "kind": "leasing", "name": "Лизинг авто", "legal_entity_id": env["le"].id, "pl_article_id": a["Аренда"]})
    assert resp.status_code == 422 and "выберите статью" in resp.json()["detail"]
