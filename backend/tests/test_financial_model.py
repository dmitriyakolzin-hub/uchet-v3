"""Модель сохраняет форму/знаки/формулы отчёта, права и журнал без изменений."""
import datetime as dt
from decimal import Decimal

import pytest
from sqlalchemy import func, select

from app.models import Membership, Operation, Posting, ReportFormRow
from tests.test_article_import import load, preview, xlsx
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_management_report import FORM, MARCH, money_line, post, report
from tests.test_payment_requests import env  # noqa: F401


@pytest.fixture
def model(client, env, db):  # noqa: F811
    assert load(client, env, preview(client, env, xlsx(FORM)))["errors"] == []
    rows = report(client, env)["by_code"]
    assert client.put(f"/api/report-form-rows/{rows['2.0']['id']}", headers=env["h"], json={"formula": "2.3"}).status_code == 200
    arts = {a["code"]: a["id"] for a in client.get(f"{env['o']}/articles", headers=env["h"]).json() if a["code"]}
    executor = env["post"]("executors", {"name": "Тестовый отдел"})
    other_executor = env["post"]("executors", {"name": "Другой отдел"})
    sale = {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]}
    analytic = {"cfo": env["office"]["id"], "executor": executor["id"]}
    post(client, env,
         money_line(env, "62.01", "90.01", "1200", sale, {**analytic, "pl_item": arts["1.1."]}),
         money_line(env, "90.01", "62.01", "50", {**analytic, "pl_item": arts["1.2."]}, sale),
         money_line(env, "26", "60.01", "500", {**analytic, "pl_item": arts["2.3.1."]}, sale),
         money_line(env, "26", "60.01", "200", {**analytic, "pl_item": arts["2.3.1."]}, sale),
         money_line(env, "75", "51", "100", {"counterparty": env["cp"]["id"]},
                    {"bank_account": env["bank_acc"]["id"], "cash_flow_item": arts["2.9."]}))
    # Историческая сумма на группе: новые проводки туда запрещены, но отчёт обязан её учитывать.
    legacy = db.scalar(select(Posting).where(Posting.amount == Decimal("200")))
    legacy.dt_pl_article_id = arts["2.3."]
    db.add_all([
        ReportFormRow(organization_id=env["org"].id, position=100, code="9.1", name="Рентабельность",
                      kind="indicator", formula="3.2 / 1.0", value_format="percent"),
        ReportFormRow(organization_id=env["org"].id, position=101, code="9.2", name="Накопленная прибыль",
                      kind="indicator", formula="3.2", cumulative=True, opening=Decimal("100"), opening_from=dt.date(2026, 1, 1)),
    ])
    db.commit()
    env.update(arts=arts, executor=executor, other_executor=other_executor)
    return env


def calculate(client, env, body=None, headers=None, **params):
    return client.post(f"{env['o']}/reports/financial-model", headers=headers or env["h"], params={**MARCH, **params},
                       json={"year": 2027, "method": "same_month", **(body or {})})


def by_code(response):
    assert response.status_code == 200, response.text
    return {r["code"]: r for r in response.json()["rows"] if r["code"]}


def test_same_management_form_and_no_writes(client, model, db):
    before = {m: db.scalar(select(func.count()).select_from(m)) for m in (Operation, Posting, ReportFormRow)}
    fact = report(client, model)
    response = calculate(client, model)
    rows = by_code(response)
    assert response.json()["source_mapping"]["2027-03"] == ["2026-03"]
    assert len(response.json()["warnings"]) == 11  # честный перенос марта в отсутствующие месяцы
    assert [(r["code"], r["kind"]) for r in response.json()["rows"]] == [(r["code"], r["kind"]) for r in fact["rows"]]
    for code, row in fact["by_code"].items():
        if code != "9.2":  # накопление в 2027 продолжает факт 2026
            assert rows[code]["values"]["2027-03"]["base"] == row["values"]["2026-03"]["fact"]
        assert rows[code]["formula"] == row["formula"]
        assert rows[code]["invert"] == row["invert"]
    assert rows["2.3"]["values"]["2027-03"]["base"] == "700.00"  # группа + лист без задвоения
    assert rows["9.1"]["values"]["total"]["base"] == "0.3913"  # отношение годовых сумм
    assert rows["9.2"]["values"]["2027-01"]["base"] == "1000.00"  # 100 + 450 факта + 450 модели
    assert rows["9.2"]["values"]["total"]["base"] == "5950.00"  # последний месяц, не сумма остатков
    assert rows["2.9"]["values"]["total"]["base"] == "1200.00"  # статья только ДДС
    assert all(r["values"]["total"]["dev"] == "0.00" or Decimal(r["values"]["total"]["dev"]) == 0 for r in rows.values())
    assert before == {m: db.scalar(select(func.count()).select_from(m)) for m in before}
    assert report(client, model) == fact


def test_changes_compound_once_and_manual_wins(client, model):
    fact_rows = report(client, model)["by_code"]
    rows = by_code(calculate(client, model, {"adjustments": [
        {"article_id": model["arts"]["2.3."], "percent": "10"},
        {"article_id": model["arts"]["2.3.1."], "percent": "20"},
        {"article_id": model["arts"]["2.3.1."], "percent": "10", "month": 2},
        {"article_id": model["arts"]["1.1."], "percent": "10"},
    ], "overrides": [
        {"row_id": fact_rows["2.3.1"]["id"], "month": 3, "amount": "123.45"},
        {"row_id": fact_rows["1.2"]["id"], "month": 3, "amount": "70.01"},
        {"row_id": fact_rows["2.9"]["id"], "month": 3, "amount": "90.55"},
    ]}))
    assert rows["2.3"]["values"]["2027-01"]["scenario"] == "880.00"  # 200*1.1 + 500*1.1*1.2
    assert rows["2.3"]["values"]["2027-02"]["scenario"] == "946.00"
    assert rows["2.3"]["values"]["2027-03"]["scenario"] == "343.45"  # прямая группа 220 + ручной лист
    assert rows["1.2"]["values"]["2027-03"]["scenario"] == "70.01"  # сохранён обратный знак скидки
    assert rows["1.0"]["values"]["2027-03"]["scenario"] == "1249.99"
    assert rows["3.2"]["values"]["2027-03"]["scenario"] == "906.54"
    assert rows["2.9"]["values"]["2027-03"]["scenario"] == "90.55"
    assert rows["2.3"]["values"]["2027-01"]["dev"] == "180.00"


def test_average_includes_zero_month_and_decimal_rounding(client, model):
    rows = by_code(calculate(client, model, {"method": "average", "adjustments": [
        {"article_id": model["arts"]["1.2."], "percent": "0.01"},
    ]}, date_from="2026-02-01"))
    assert rows["1.1"]["values"]["2027-01"]["base"] == "600.00"
    assert rows["1.2"]["values"]["2027-01"]["scenario"] == "25.00"
    # 50 * 1.0001 = 50.005 — округляем денежные суммы HALF_UP на сервере.
    one_month = by_code(calculate(client, model, {"adjustments": [
        {"article_id": model["arts"]["1.2."], "percent": "0.01"}]}))
    assert one_month["1.2"]["values"]["2027-01"]["scenario"] == "50.01"
    empty = calculate(client, model, date_from="2025-01-01", date_to="2025-12-31").json()
    assert empty["has_data"] is False and "нет операций" in empty["warnings"][0]


def test_validation_and_visible_formula_errors(client, model):
    rows = report(client, model)["by_code"]
    for body in (
        {"adjustments": [{"article_id": 999999, "percent": "1"}]},
        {"adjustments": [{"article_id": model["arts"]["1.1."], "percent": "NaN"}]},
        {"adjustments": [{"article_id": model["arts"]["1.1."], "percent": "-101"}]},
        {"adjustments": [{"article_id": model["arts"]["1.1."], "percent": "1"}] * 2},
        {"overrides": [{"row_id": rows["2.3"]["id"], "month": 1, "amount": "1"}]},
        {"overrides": [{"row_id": rows["3.2"]["id"], "month": 1, "amount": "1"}]},
        {"overrides": [{"row_id": rows["1.1"]["id"], "month": 13, "amount": "1"}]},
        {"overrides": [{"row_id": rows["1.1"]["id"], "month": 1, "amount": "1.001"}]},
    ):
        assert calculate(client, model, body).status_code == 422, body
    assert calculate(client, model, date_from="2024-01-01", date_to="2026-12-31").status_code == 422
    assert client.put(f"/api/report-form-rows/{rows['2.0']['id']}", headers=model["h"], json={"formula": "99.99"}).status_code == 200
    assert "99.99" in by_code(calculate(client, model))["2.0"]["error"]


def test_cfo_cfu_legal_entity_and_user_scope(client, model, db, make_user, headers_for):
    sale = {"counterparty": model["cp"]["id"], "contract": model["contract"]["id"]}
    post(client, model, money_line(model, "62.01", "90.01", "300", sale,
         {"cfo": model["shop"]["id"], "executor": model["other_executor"]["id"], "pl_item": model["arts"]["1.1."]}))
    assert by_code(calculate(client, model))["1.1"]["values"]["2027-01"]["base"] == "1500.00"
    assert by_code(calculate(client, model, headers=model["head"]))["1.1"]["values"]["2027-01"]["base"] == "1200.00"
    assert by_code(calculate(client, model, executor_id=model["other_executor"]["id"]))["1.1"]["values"]["2027-01"]["base"] == "300.00"
    assert by_code(calculate(client, model, cfo_id=model["shop"]["id"]))["1.1"]["values"]["2027-01"]["base"] == "300.00"
    assert calculate(client, model, headers=model["head"], cfo_id=model["shop"]["id"]).status_code == 404
    own = make_user(login="model-executor")
    db.add(Membership(user_id=own.id, organization_id=model["org"].id, role="executor_head", executor_id=model["executor"]["id"]))
    db.commit()
    assert by_code(calculate(client, model, headers=headers_for(own)))["1.1"]["values"]["2027-01"]["base"] == "1200.00"
    assert calculate(client, model, headers=headers_for(own), executor_id=model["other_executor"]["id"]).status_code == 404
    assert calculate(client, model, headers=model["other"]).status_code == 404
    assert calculate(client, model, legal_entity_id=999999).status_code == 404
    assert calculate(client, model, executor_id=999999).status_code == 404


@pytest.fixture
def food(client, model):
    sale = {"counterparty": model["cp"]["id"], "contract": model["contract"]["id"]}
    analytic = {"cfo": model["office"]["id"], "executor": model["executor"]["id"]}
    post(client, model, money_line(model, "26", "60.01", "230", {**analytic, "pl_item": model["arts"]["2.1."]}, sale))
    model.update(sale=sale, analytic=analytic)
    return model


def growth(env, percent="10"):
    return {"adjustments": [{"article_id": env["arts"][code], "percent": percent} for code in ("1.1.", "1.2.")]}


def test_foodcost_follows_net_revenue_both_directions(client, food):
    response = calculate(client, food, growth(food))
    rows = by_code(response)
    assert response.json()["cost_links"] == [food["arts"]["2.1."]]
    assert response.json()["revenue_title"] == "1.0 Выручка со скидками"
    assert rows["1.0"]["values"]["2027-01"]["scenario"] == "1265.00"
    assert rows["2.1"]["values"]["2027-01"] == {"base": "230.00", "scenario": "253.00", "dev": "23.00"}
    assert rows["2.3"]["values"]["2027-01"]["scenario"] == "700.00"  # постоянный расход не связан автоматически
    assert rows["3.2"]["values"]["2027-01"]["scenario"] == "312.00"
    summary = response.json()["cost_summary"][0]
    assert (summary["base_share"], summary["scenario_share"]) == ("0.2000", "0.2000")
    assert by_code(calculate(client, food, growth(food, "-50")))["2.1"]["values"]["2027-01"]["scenario"] == "115.00"
    disabled = by_code(calculate(client, food, {**growth(food), "cost_links": []}))
    assert disabled["2.1"]["values"]["2027-01"]["scenario"] == "230.00"


def test_foodcost_uses_manual_sales_and_efficiency_manual_cost_wins(client, food):
    form = report(client, food)["by_code"]
    rows = by_code(calculate(client, food, {"adjustments": [{"article_id": food["arts"]["2.1."], "percent": "-5"}],
        "overrides": [
            {"row_id": form["1.1"]["id"], "month": 1, "amount": "1315"},
            {"row_id": form["2.1"]["id"], "month": 2, "amount": "222.22"},
            {"row_id": form["1.1"]["id"], "month": 3, "amount": "50"},
        ]}))
    assert rows["2.1"]["values"]["2027-01"]["scenario"] == "240.35"  # 230 * 1.1 * 0.95
    assert rows["2.1"]["values"]["2027-02"]["scenario"] == "222.22"
    assert rows["2.1"]["values"]["2027-03"]["scenario"] == "0.00"  # выручка 0: переменный расход 0
    assert rows["2.1"]["values"]["2027-04"]["scenario"] == "218.50"


def test_linked_group_and_child_scale_direct_amounts_once(client, food):
    child = client.post(f"{food['o']}/articles", headers=food["h"], json={
        "name": "Ингредиенты", "code": "2.1.1.", "parent_id": food["arts"]["2.1."], "is_pl": True, "pl_section": "cost"})
    assert child.status_code == 201, child.text
    child = child.json()
    form = report(client, food)["by_code"]
    added = client.post(f"{food['o']}/report-form-rows", headers=food["h"], json={
        "article_id": child["id"], "after_id": form["2.1"]["id"]})
    assert added.status_code == 201, added.text
    post(client, food, money_line(food, "26", "60.01", "100", {**food["analytic"], "pl_item": child["id"]}, food["sale"]))
    rows = by_code(calculate(client, food, {**growth(food), "cost_links": [food["arts"]["2.1."], child["id"]]}))
    assert rows["2.1"]["values"]["2027-01"]["scenario"] == "363.00"  # (230 + 100) * 1.1, не повторно
    assert rows["2.1.1"]["values"]["2027-01"]["scenario"] == "110.00"


def test_cost_link_validation_and_revenue_cycle(client, food):
    for ids in ([999999], [food["arts"]["1.1."]], [food["arts"]["2.9."]], [food["arts"]["2.1."]] * 2):
        assert calculate(client, food, {"cost_links": ids}).status_code == 422
    row = report(client, food)["by_code"]["1.0"]
    assert client.put(f"/api/report-form-rows/{row['id']}", headers=food["h"], json={"formula": "1.1 - 1.2 - 2.1"}).status_code == 200
    response = calculate(client, food, {"cost_links": [food["arts"]["2.1."]]})
    assert response.status_code == 422 and "цикл" in response.json()["detail"]
    auto = calculate(client, food).json()
    assert auto["cost_links"] == [] and any("цикл" in w for w in auto["warnings"])


def test_zero_base_revenue_warns_without_inventing_foodcost_ratio(client, food):
    post(client, food, money_line(food, "90.01", "62.01", "1150", {**food["analytic"], "pl_item": food["arts"]["1.1."]}, food["sale"]))
    row = report(client, food)["by_code"]["1.1"]
    response = calculate(client, food, {"overrides": [{"row_id": row["id"], "month": 1, "amount": "1315"}]})
    rows = by_code(response)
    assert rows["2.1"]["values"]["2027-01"]["scenario"] == "230.00"
    assert response.json()["cost_summary"][0]["base_share"] is None
    assert any("положительная базовая" in w for w in response.json()["warnings"])


def test_cost_link_uses_selected_cfo_basis(client, food):
    other = {"cfo": food["shop"]["id"], "executor": food["other_executor"]["id"]}
    post(client, food,
         money_line(food, "62.01", "90.01", "1450", food["sale"], {**other, "pl_item": food["arts"]["1.1."]}),
         money_line(food, "26", "60.01", "580", {**other, "pl_item": food["arts"]["2.1."]}, food["sale"]))
    own = calculate(client, food, growth(food), headers=food["head"])
    assert by_code(own)["2.1"]["values"]["2027-01"]["scenario"] == "253.00"
    assert own.json()["cost_summary"][0]["base_share"] == "0.2000"
    shop = calculate(client, food, growth(food), cfo_id=food["shop"]["id"])
    assert by_code(shop)["2.1"]["values"]["2027-01"]["scenario"] == "638.00"
    assert shop.json()["cost_summary"][0]["base_share"] == "0.4000"


def test_cost_link_preserves_seasonal_monthly_shares(client, food):
    response = client.post(f"{food['o']}/operations?post=true", headers=food["h"], json={
        "legal_entity_id": food["le"].id, "op_date": "2026-04-10", "postings": [
            money_line(food, "62.01", "90.01", "1000", food["sale"], {**food["analytic"], "pl_item": food["arts"]["1.1."]}),
            money_line(food, "26", "60.01", "400", {**food["analytic"], "pl_item": food["arts"]["2.1."]}, food["sale"])]})
    assert response.status_code == 201, response.text
    rows = by_code(calculate(client, food, growth(food), date_to="2026-04-30"))
    assert rows["2.1"]["values"]["2027-03"]["scenario"] == "253.00"  # 20 % мартовской выручки
    assert rows["2.1"]["values"]["2027-04"]["scenario"] == "440.00"  # 40 % апрельской выручки
