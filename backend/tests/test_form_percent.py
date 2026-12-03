"""Управленческий отчёт: «×» и «÷» в формулах, показатели в процентах, накопительный итог, свои показатели
(docs/TZ.md, раздел 35, «Детали 27.1»). Форма и суммы вымышленные."""

from decimal import Decimal

from app.services.management_report import FormulaError, evaluate, parse_formula
from tests.test_article_import import load, preview, xlsx
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_management_report import FORM, money_line, report
from tests.test_payment_requests import env  # noqa: F401


def test_multiply_divide():
    values = {"1": Decimal(10), "2": Decimal(4), "3": Decimal(0)}
    for text, expected in (("1 * 2", 40), ("1 / 2", Decimal("2.5")), ("1 - 2 * 2", -6), ("(1 - 2) * 2", 24),
                           ("1 / 3", 0), ("-(1 + 2) / 2", Decimal("-3.5")), ("1 × 2 ÷ 2", 10), ("1 : 2", Decimal("2.5"))):
        assert evaluate(parse_formula(text), lambda c: values[c]) == expected, text
    for bad in ("1 *", "* 1", "1 * * 2", "1 / (2", "(1 2)"):
        try:
            parse_formula(bad)
        except FormulaError:
            continue
        raise AssertionError(bad)


def post_on(client, env, day, *postings):
    resp = client.post(f"{env['o']}/operations?post=true", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": day, "postings": list(postings)})
    assert resp.status_code == 201, resp.text


def test_percent_and_cumulative_rows(client, env):
    load(client, env, preview(client, env, xlsx(FORM)))
    arts = {a["code"]: a["id"] for a in client.get(f"{env['o']}/articles", headers=env["h"]).json() if a["code"]}
    office, sale = env["office"]["id"], {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}
    post_on(client, env, "2026-01-15", money_line(env, "62.01", "90.01", "10000", sale, {"cfo": office, "pl_item": arts["1.1."]}))
    post_on(client, env, "2026-03-10", money_line(env, "62.01", "90.01", "120000", sale, {"cfo": office, "pl_item": arts["1.1."]}))
    post_on(client, env, "2026-03-10", money_line(env, "90.01", "62.01", "5000", {"cfo": office, "pl_item": arts["1.2."]}, sale))
    post_on(client, env, "2026-03-10", money_line(env, "26", "60.01", "50000", {"cfo": office, "pl_item": arts["2.3.1."]}, sale))
    rows = report(client, env)["by_code"]
    url = f"{env['o']}/report-form-rows"

    # свой показатель в процентах: аренда к выручке
    body = {"name": "Кост аренды", "code": "7.1", "formula": "2.3 / 1.0", "value_format": "percent",
            "after_id": rows["2.3"]["id"]}
    assert client.post(url, headers=env["ceo"], json=body).status_code == 403
    assert client.post(url, headers=env["h"], json={**body, "formula": "2.3 /"}).status_code == 422
    assert client.post(url, headers=env["h"], json={**body, "code": "2.3"}).status_code == 422  # код занят
    assert client.post(url, headers=env["h"], json={**body, "cumulative": True}).status_code == 422
    resp = client.post(url, headers=env["h"], json=body)
    assert resp.status_code == 201, resp.text
    percent_id = resp.json()["id"]
    # накопительный «фонд»: начальное значение + операционная прибыль с января
    resp = client.post(url, headers=env["h"], json={"name": "Фонд на конец месяца", "code": "7.2", "formula": "1.0 - 2.3",
                                                    "cumulative": True, "opening": "1000", "after_id": percent_id})
    assert resp.status_code == 201, resp.text
    fund_id = resp.json()["id"]

    data = report(client, env)
    rows = data["by_code"]
    codes = [r["code"] for r in data["rows"]]
    assert codes.index("7.1") == codes.index("2.3") + 1 and codes.index("7.2") == codes.index("7.1") + 1
    share = rows["7.1"]["values"]["total"]["fact"]
    assert rows["7.1"]["value_format"] == "percent" and share == "0.4348"  # 50 000 / 115 000
    # март: 1000 + январь 10 000 + март (115 000 − 50 000)
    assert rows["7.2"]["values"]["2026-03"]["fact"] == "76000.00" and rows["7.2"]["values"]["total"]["fact"] == "76000.00"
    quarter = report(client, env, date_from="2026-01-01", date_to="2026-03-31")["by_code"]["7.2"]["values"]
    assert [quarter[k]["fact"] for k in ("2026-01", "2026-02", "2026-03", "total")] == \
        ["11000.00", "11000.00", "76000.00", "76000.00"]
    # копить с февраля: январь не входит
    assert client.put(f"/api/report-form-rows/{fund_id}", headers=env["h"], json={
        "formula": "1.0 - 2.3", "opening_from": "2026-02-15"}).status_code == 200
    quarter = report(client, env, date_from="2026-01-01", date_to="2026-03-31")["by_code"]["7.2"]["values"]
    assert [quarter[k]["fact"] for k in ("2026-01", "2026-02", "2026-03")] == ["0.00", "1000.00", "66000.00"]

    # у строки-статьи процентов и накопления нет; строку справочника удалить нельзя
    assert client.put(f"/api/report-form-rows/{rows['2.3']['id']}", headers=env["h"],
                      json={"value_format": "percent"}).status_code == 422
    assert client.delete(f"/api/report-form-rows/{rows['2.3']['id']}", headers=env["h"]).status_code == 422
    assert client.get(f"{env['o']}/reports/management.xlsx", headers=env["h"],
                      params={"date_from": "2026-03-01", "date_to": "2026-03-31"}).status_code == 200

    # повторная загрузка справочника: свои показатели остаются на месте, признаки строк файла — тоже
    client.put(f"/api/report-form-rows/{rows['3.1']['id']}", headers=env["h"],
               json={"formula": rows["3.1"]["formula"], "invert": False, "value_format": "money", "cumulative": True})
    load(client, env, preview(client, env, xlsx(FORM)))
    data = report(client, env)
    codes = [r["code"] for r in data["rows"]]
    assert codes.index("7.1") == codes.index("2.3") + 1 and codes.index("7.2") == codes.index("7.1") + 1
    assert data["by_code"]["3.1"]["cumulative"] is True and data["by_code"]["7.2"]["opening"] == "1000.00"

    new_id = data["by_code"]["7.1"]["id"]
    assert client.delete(f"/api/report-form-rows/{new_id}", headers=env["h"]).status_code == 204
    assert "7.1" not in report(client, env)["by_code"]


def test_article_row_added(client, env):
    """Подстатья, которой нет в загруженном файле, добавляется строкой отчёта (27.2) и вкладывается в статью."""
    load(client, env, preview(client, env, xlsx(FORM)))
    arts = {a["code"]: a for a in client.get(f"{env['o']}/articles", headers=env["h"]).json() if a["code"]}
    rent = arts["2.3.1."]
    resp = client.post(f"{env['o']}/articles", headers=env["h"], json={
        "name": "Коммунальные", "code": "2.3.2.", "parent_id": arts["2.3."]["id"], "is_pl": True,
        "pl_section": rent["pl_section"]})
    assert resp.status_code == 201, resp.text
    new = resp.json()
    office, sale = env["office"]["id"], {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}
    post_on(client, env, "2026-03-10", money_line(env, "26", "60.01", "7000", {"cfo": office, "pl_item": new["id"]}, sale))
    rows = report(client, env)["by_code"]
    url = f"{env['o']}/report-form-rows"
    assert client.post(url, headers=env["h"], json={"article_id": rent["id"]}).status_code == 422  # уже в форме
    resp = client.post(url, headers=env["h"], json={"article_id": new["id"], "after_id": rows["2.3.1"]["id"]})
    assert resp.status_code == 201, resp.text
    row = report(client, env)["by_code"]["2.3.2"]
    assert row["kind"] == "article" and row["title"] == "Коммунальные" and row["added"] is True
    assert row["parent"] == rows["2.3"]["key"] and row["values"]["total"]["fact"] == "7000.00"
    # повторная загрузка файла строку сохраняет; убрать её можно
    load(client, env, preview(client, env, xlsx(FORM)))
    row = report(client, env)["by_code"]["2.3.2"]
    assert row["values"]["total"]["fact"] == "7000.00"
    assert client.delete(f"/api/report-form-rows/{row['id']}", headers=env["h"]).status_code == 204


def test_indicator_direction(client, env):
    """Направление «что лучше» у показателя — как у первой строки формулы (подсветка к среднему, 27.6)."""
    load(client, env, preview(client, env, xlsx(FORM)))
    rows = report(client, env)["by_code"]
    assert rows["1.0"]["better"] == 1  # 1.1 − 1.2: выручка
    assert rows["2.3"]["better"] == -1  # статья расхода
    client.post(f"{env['o']}/report-form-rows", headers=env["h"], json={
        "name": "Кост аренды", "code": "7.1", "formula": "2.3 / 1.0", "value_format": "percent"})
    client.post(f"{env['o']}/report-form-rows", headers=env["h"], json={"name": "Прибыль", "code": "7.2", "formula": "3.1 - 2.3"})
    rows = report(client, env)["by_code"]
    assert rows["7.1"]["better"] == -1 and rows["7.2"]["better"] == 1 and rows["3.1"]["better"] == 1
