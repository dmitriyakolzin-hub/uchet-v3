"""Штатное расписание, шаг 25.2 (docs/TZ.md, раздел 33, «Детали 25.2»). Данные вымышленные."""

from tests.test_plan_grid import env  # noqa: F401
from tests.test_users import admin  # noqa: F401


def test_staff(client, env, db, make_user, headers_for, admin):  # noqa: F811
    o, h = env["o"], env["h"]
    url = f"{o}/staff"
    seller = {"cfo_id": env["shop"]["id"], "title": "Продавец", "pl_item_id": env["art"]["Оплата труда — коммерческий персонал"],
              "term": {"valid_from": "2027-01-01", "headcount": "2", "salary": "50000", "bonus_percent": "10"}}
    assert client.post(f"{o}/staff-positions", headers=env["ceo"], json=seller).status_code == 403
    assert client.post(f"{o}/staff-positions", headers=env["head"], json=seller).status_code == 403
    resp = client.post(f"{o}/staff-positions", headers=h, json=seller)
    assert resp.status_code == 201, resp.text
    seller_id = resp.json()["id"]
    driver = client.post(f"{o}/staff-positions", headers=h, json={
        "cfo_id": env["logistics"]["id"], "title": "Водитель",
        "term": {"valid_from": "2027-01-01", "headcount": "1", "salary": "60000"}}).json()["id"]
    assert client.post(f"{o}/staff-positions", headers=h, json=seller | {"title": " "}).status_code == 422

    # сотрудник на должности: ЦФО — должности; второй — без должности в логистике
    person = client.post(f"{o}/employees", headers=h, json={"full_name": "Петров П.", "staff_position_id": seller_id,
                                                            "hired_on": "2026-05-01"}).json()
    assert (person["cfo_id"], person["position"]) == (env["shop"]["id"], "Продавец")
    client.post(f"/api/employees/{person['id']}/salaries", headers=h, json={"valid_from": "2026-05-01", "amount": "52000"})
    client.post(f"{o}/employees", headers=h, json={"full_name": "Сидоров С.", "cfo_id": env["logistics"]["id"]})

    data = client.get(url, headers=h, params={"month": "2027-02"}).json()
    by = {p["title"]: p for p in data["positions"]}
    assert (by["Продавец"]["fot"], by["Продавец"]["vacancies"]) == ("110000.00", "1.00")
    assert [(x["full_name"], x["salary"]) for x in by["Продавец"]["people"]] == [("Петров П.", "52000.00")]
    assert [x["full_name"] for x in data["unassigned"]] == ["Сидоров С."]
    assert (data["total_fot"], data["can_edit"]) == ("170000.00", True)

    # условия с марта: 3 ставки
    resp = client.post(f"/api/staff-positions/{seller_id}/terms", headers=h,
                       json={"valid_from": "2027-03-15", "headcount": "3", "salary": "50000", "bonus_percent": "10"})
    assert resp.status_code == 200 and resp.json()["valid_from"] == "2027-03-01"
    march = {p["title"]: p for p in client.get(url, headers=h, params={"month": "2027-03"}).json()["positions"]}
    assert march["Продавец"]["fot"] == "165000.00"
    assert len(client.get(f"/api/staff-positions/{seller_id}/terms", headers=h).json()) == 2

    # руководитель ЦФО «Торговли» видит свою ветку (с окладами), но не меняет
    head = client.get(url, headers=env["head"], params={"month": "2027-02"}).json()
    assert [p["title"] for p in head["positions"]] == ["Продавец"] and head["can_edit"] is False
    assert head["positions"][0]["people"][0]["salary"] == "52000.00" and head["unassigned"] == []
    assert client.get(f"/api/staff-positions/{driver}/terms", headers=env["head"]).status_code == 404
    assert client.put(f"/api/staff-positions/{seller_id}", headers=env["head"],
                      json={"cfo_id": env["shop"]["id"], "title": "Кассир"}).status_code == 403

    # руководитель ЦФУ — только должности своего ЦФУ
    executor = client.post(f"{o}/executors", headers=h, json={"name": "Маркетинг"}).json()
    client.post(f"{o}/staff-positions", headers=h, json={
        "cfo_id": env["company"]["id"], "executor_id": executor["id"], "title": "Маркетолог",
        "term": {"valid_from": "2027-01-01", "headcount": "1", "salary": "70000"}})
    boss = make_user(login="mkt")
    client.put(f"/api/users/{boss.id}/memberships", headers=headers_for(admin), json={"memberships": [
        {"organization_id": env["org"].id, "role": "executor_head", "executor_id": executor["id"]}]})
    mine = client.get(url, headers=headers_for(boss), params={"month": "2027-02"}).json()
    assert [p["title"] for p in mine["positions"]] == ["Маркетолог"]

    # должность с людьми не удаляется; без людей — удаляется
    assert client.delete(f"/api/staff-positions/{seller_id}", headers=h).status_code == 422
    assert client.delete(f"/api/staff-positions/{driver}", headers=h).status_code == 204
    assert client.get(url, headers=h, params={"month": "март"}).status_code == 422
