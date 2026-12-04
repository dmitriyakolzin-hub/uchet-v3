"""Перенос строки управленческого отчёта и включение её в сумму другой статьи (docs/TZ.md, раздел 36, «Детали 28.5»).
Форма и суммы вымышленные."""

from tests.test_article_import import ROWS, load, preview, xlsx
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_management_report import money_line, report
from tests.test_payment_requests import env  # noqa: F401


def post_on(client, env, day, *postings):
    resp = client.post(f"{env['o']}/operations?post=true", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": day, "postings": list(postings)})
    assert resp.status_code == 201, resp.text


def codes(data):
    return [r["code"] for r in data["rows"] if r["code"]]


def test_move_row_into_sum(client, env):
    load(client, env, preview(client, env, xlsx(ROWS)))
    arts = {a["code"]: a["id"] for a in client.get(f"{env['o']}/articles", headers=env["h"]).json() if a["code"]}
    bank = env["bank_acc"]["id"]
    post_on(client, env, "2026-03-10", money_line(env, "75", "51", "10000", {"counterparty": env["cp"]["id"]},
                                                  {"bank_account": bank, "cash_flow_item": arts["2.9."]}))
    post_on(client, env, "2026-03-11", money_line(env, "60.01", "51", "3000",
                                                  {"counterparty": env["cp"]["id"], "contract": env["contract"]["id"]},
                                                  {"bank_account": bank, "cash_flow_item": arts["4.3.3."]}))
    rows = report(client, env)["by_code"]
    fund, invest, equipment = rows["2.9"], rows["4.3"], rows["4.3.3"]
    url = f"/api/report-form-rows/{fund['id']}/move"
    body = {"after_id": equipment["id"], "change_sum": True, "into_id": invest["id"]}

    assert client.post(url, headers=env["ceo"], json=body).status_code == 403
    assert client.post(url, headers=env["h"], json={**body, "after_id": fund["id"]}).status_code == 422
    assert client.post(url, headers=env["h"], json={**body, "into_id": rows["1.0"]["id"]}).status_code == 422  # показатель
    assert client.post(f"/api/report-form-rows/{rows['1.0']['id']}/move", headers=env["h"],
                       json={"after_id": equipment["id"], "change_sum": True}).status_code == 422
    resp = client.post(url, headers=env["h"], json=body)
    assert resp.status_code == 200, resp.text

    data = report(client, env)
    order = codes(data)
    assert order.index("2.9") == order.index("4.3.3") + 1
    assert data["by_code"]["2.9"]["parent"] == data["by_code"]["4.3"]["key"]
    tree = {a["id"]: a for a in client.get(f"{env['o']}/articles", headers=env["h"]).json()}
    assert tree[arts["2.9."]]["parent_id"] == arts["4.3."]
    assert data["by_code"]["4.3"]["values"]["total"]["fact"] == "13000.00"  # 3 000 + фонд 10 000

    # повторная загрузка того же файла перенос сохраняет
    load(client, env, preview(client, env, xlsx(ROWS)))
    data = report(client, env)
    order = codes(data)
    assert order.index("2.9") == order.index("4.3.3") + 1
    assert data["by_code"]["2.9"]["parent"] == data["by_code"]["4.3"]["key"]

    # перенос только места (после загрузки у строк новые номера): сразу после 4.3, статья остаётся в её сумме
    rows = data["by_code"]
    url = f"/api/report-form-rows/{rows['2.9']['id']}/move"
    assert client.post(url, headers=env["h"], json={"after_id": rows["4.3"]["id"]}).status_code == 200
    data = report(client, env)
    order = codes(data)
    assert order.index("2.9") == order.index("4.3") + 1 and data["by_code"]["2.9"]["parent"] == data["by_code"]["4.3"]["key"]
    assert client.post(url, headers=env["h"], json={"after_id": None}).status_code == 200
    assert codes(report(client, env))[0] == "2.9"
    # вывести из суммы — на верхний уровень
    assert client.post(url, headers=env["h"], json={"after_id": rows["2.8.1"]["id"], "change_sum": True}).status_code == 200
    data = report(client, env)
    order = codes(data)
    assert order.index("2.9") == order.index("2.8.1") + 1 and data["by_code"]["2.9"]["parent"] is None
