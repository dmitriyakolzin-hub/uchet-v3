"""Дашборд, шаг 26.3 «Аномалии» (docs/TZ.md, раздел 34). Данные вымышленные."""

import datetime as dt

from tests.test_money_page import env, op, pay  # noqa: F401
from tests.test_plan_fact import PERIOD, grid_env  # noqa: F401
from tests.test_plan_fact import env as pf_env  # noqa: F401
from tests.test_users import admin  # noqa: F401

PARAMS = {"date_from": "2026-10-01", "date_to": "2026-10-31"}


def rent(env, amount):
    return {"debit_account_id": env["acc"]["44"], "credit_account_id": env["acc"]["60.01"], "amount": amount,
            "debit": {"cfo": env["shop"]["id"], "pl_item": env["art"]["Аренда"]},
            "credit": {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}}


def test_dashboard_anomalies(client, env, db):  # noqa: F811
    from app.models import Operation

    for month in ("07", "08", "09"):
        op(client, env, [rent(env, "10000")], op_date=f"2026-{month}-15")
    op(client, env, [rent(env, "30000")], op_date="2026-10-15")  # +200 % к среднему 10 000
    big = op(client, env, [pay(env, "600000")], op_date="2026-10-05")
    first = op(client, env, [pay(env, "7000")], op_date="2026-10-10")
    second = op(client, env, [pay(env, "7000")], op_date="2026-10-12")
    op(client, env, [pay(env, "7000")], op_date="2026-10-25")  # через 13 дней — не дубль
    draft = op(client, env, [pay(env, "100")], op_date="2026-10-20", post=False)
    fresh = op(client, env, [pay(env, "200")], op_date="2026-10-21", post=False)
    db.get(Operation, draft["id"]).created_at = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=20)
    db.commit()

    url = f"{env['o']}/dashboard/anomalies"
    resp = client.get(url, headers=env["h"], params=PARAMS)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    by_kind = {}
    for a in data["items"]:
        by_kind.setdefault(a["kind"], []).append(a)
    assert {k["key"]: k["count"] for k in data["kinds"]} == {"growth": 1, "large": 1, "duplicate": 1, "overrun": 0,
                                                             "draft": 1}
    growth = by_kind["growth"][0]
    assert growth["amount"] == "20000.00" and "200 %" in growth["detail"]
    assert by_kind["large"][0]["operation_ids"] == [big["id"]]
    assert by_kind["duplicate"][0]["operation_ids"] == [first["id"], second["id"]]
    assert by_kind["draft"][0]["operation_ids"] == [draft["id"]] and fresh["id"] not in by_kind["draft"][0]["operation_ids"]
    assert data["can_edit"] is True
    # расшифровка роста — проводки статьи за месяц
    lines = client.get(f"{env['o']}/reports/lines", headers=env["h"], params={
        **PARAMS, **growth["drill"], "opening": "false"}).json()
    assert lines["debit"] == "30000.00"

    # пороги: ФД меняет, CEO — нет; крупный платёж от 1 млн — аномалии нет
    put = f"{env['o']}/anomaly-settings"
    assert client.put(put, headers=env["headers_for"](env["ceo"]), json={"large_payment": 1}).status_code == 403
    assert client.put(put, headers=env["h"], json={"large_payment": -1}).status_code == 422
    assert client.put(put, headers=env["h"], json={"oops": 1}).status_code == 422
    resp = client.put(put, headers=env["h"], json={"large_payment": 1000000, "draft_days": 30})
    assert resp.status_code == 200, resp.text
    counts = {k["key"]: k["count"] for k in client.get(url, headers=env["h"], params=PARAMS).json()["kinds"]}
    assert (counts["large"], counts["draft"]) == (0, 0)
    ceo = client.get(url, headers=env["headers_for"](env["ceo"]), params=PARAMS).json()
    assert ceo["can_edit"] is False
    assert client.get(url, headers=env["headers_for"](env["other_fd"]), params=PARAMS).status_code == 404


def test_overrun(client, pf_env):  # noqa: F811
    env = pf_env
    url = f"{env['o']}/dashboard/anomalies"
    feb = {"date_from": "2027-02-01", "date_to": "2027-02-28"}  # план 1 000, факт 1 100 — на 10 % больше
    kinds = lambda: {k["key"]: k["count"] for k in client.get(url, headers=env["h"], params=feb).json()["kinds"]}  # noqa: E731
    assert kinds()["overrun"] == 0  # порог 10 % — «больше», а не «не меньше»
    assert client.put(f"{env['o']}/anomaly-settings", headers=env["h"], json={"overrun_pct": 5}).status_code == 200
    assert kinds()["overrun"] == 1
    assert client.get(url, headers=env["h"], params=PERIOD).status_code == 200
