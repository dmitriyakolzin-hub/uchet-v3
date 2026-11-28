"""Дашборд, шаг 26.2 «Расходы» (docs/TZ.md, раздел 34). Данные — из теста план/факта (аренда магазина)."""

from tests.test_plan_fact import PERIOD, env, grid_env  # noqa: F401
from tests.test_users import admin  # noqa: F401


def test_dashboard_costs(client, env):  # noqa: F811
    url = f"{env['o']}/dashboard/costs"
    resp = client.get(url, headers=env["h"], params=PERIOD)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    months = {m["month"]: m for m in data["months"]}
    assert len(months) == 12 and list(months)[-1] == "2027-02"
    assert (months["2027-01"]["total"], months["2027-02"]["selling"]) == ("900.00", "1100.00")
    rent = env["art"]["Аренда"]
    assert data["total"] == "2000.00"
    assert [(s["key"], s["amount"]) for s in data["top"]] == [(f"pl_item:{rent}", "2000.00")]
    assert [(s["title"], s["amount"]) for s in data["by_cfo"]] == [("Торговля", "2000.00")]  # под «Компанией»
    assert [(b["article_id"], b["plan"], b["fact"], b["pct"]) for b in data["budget"]] == [
        (rent, "2200.00", "2000.00", "90.9")]
    # руководитель ЦФО «Торговли»: ветка — его, по ЦФО — подчинённые «Торговли»
    head = client.get(url, headers=env["head"], params=PERIOD).json()
    assert [(s["title"], s["amount"]) for s in head["by_cfo"]] == [("Магазин 1", "2000.00")]
    # расшифровка доли ЦФО — те же проводки (только статьи расходов), разница дебет − кредит = цифра дашборда
    cfo = data["by_cfo"][0]
    lines = client.get(f"{env['o']}/reports/lines", headers=env["h"], params={
        **PERIOD, "cfo_id": cfo["ref_id"], "pl_section": [s["key"] for s in data["sections"]], "opening": "false",
        "exclude_corr_account_id": data["reformation_ids"]})
    assert lines.status_code == 200, lines.text
    body = lines.json()
    from decimal import Decimal
    assert Decimal(body["debit"]) - Decimal(body["credit"]) == Decimal(cfo["amount"])
