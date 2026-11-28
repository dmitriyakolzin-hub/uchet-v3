"""Дашборд, шаг 26.1 «Деньги» (docs/TZ.md, раздел 34). Данные вымышленные."""

from decimal import Decimal

from tests.test_money_page import env, op, pay, receive, transfer  # noqa: F401


def test_dashboard_money(client, env):  # noqa: F811
    op(client, env, [receive(env, "100000")], op_date="2026-09-10")
    op(client, env, [pay(env, "30000")], op_date="2026-10-05")
    op(client, env, [transfer(env, "20000")], op_date="2026-10-06")  # перевод между своими — не движение
    url = f"{env['o']}/dashboard/money"
    params = {"date_from": "2026-10-01", "date_to": "2026-10-31"}
    resp = client.get(url, headers=env["h"], params=params)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert Decimal(data["total"]) == Decimal("70000")
    assert {s["name"]: s["balance"] for s in data["sources"]} == {"Основной": "50000.00", "Дополнительный": "20000.00"}
    daily = {d["date"]: d["balance"] for d in data["daily"]}
    assert (daily["2026-10-01"], daily["2026-10-05"], daily["2026-10-06"]) == ("100000.00", "70000.00", "70000.00")
    months = {m["month"]: m for m in data["months"]}
    assert len(months) == 12 and list(months)[-1] == "2026-10"
    assert (months["2026-09"]["inflow"], months["2026-10"]["outflow"], months["2026-10"]["inflow"]) == \
        ("100000.00", "30000.00", "0.00")
    assert len(data["forecast"]) == 31 and data["forecast_note"] == ""
    # расшифровка месяца — той же /reports/lines (деньги без переводов между своими)
    lines = client.get(f"{env['o']}/reports/lines", headers=env["h"], params={
        **params, "side": "credit", "account_id": data["money_account_ids"],
        "exclude_corr_account_id": data["money_account_ids"]}).json()
    assert Decimal(lines["credit"]) == Decimal(months["2026-10"]["outflow"])
    # CEO смотрит; чужая организация — 404
    assert client.get(url, headers=env["headers_for"](env["ceo"]), params=params).status_code == 200
    assert client.get(url, headers=env["headers_for"](env["other_fd"]), params=params).status_code == 404
