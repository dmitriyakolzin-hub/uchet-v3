"""Графики кредитов и лизинга → платёжный календарь и «учитывать в бюджетах» (docs/TZ.md, раздел 36, «Детали 33.2»)."""

import datetime as dt

from tests.test_closing import env  # noqa: F401
from tests.test_debts import budget, grid_row, loan


def month(n: int, day: int = 20) -> dt.date:
    today = dt.date.today().replace(day=1)
    y, m = divmod(today.month - 1 + n, 12)
    return dt.date(today.year + y, m + 1, day)


def bank_account(client, env, db):
    from app.models import Bank, Currency

    bank = Bank(bic="044525999", name="Банк")
    db.add(bank)
    db.commit()
    rub = db.query(Currency).filter_by(code="RUB").one()
    resp = client.post(f"{env['o']}/bank-accounts", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "bank_id": bank.id, "currency_id": rub.id,
        "number": "40702810900000099999", "name": "Основной"})
    assert resp.status_code == 201, resp.text
    return resp.json()


def schedule_with_lines(client, env, months=6):
    s = loan(client, env).json()
    lines = [{"pay_date": month(i).isoformat(), "principal": "100000", "interest": str(10000 - i * 1000)}
             for i in range(months)]
    resp = client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=lines)
    assert resp.status_code == 200, resp.text
    return resp.json()


def periodic(client, env, schedule_name):
    rows = client.get(f"{env['o']}/periodic-payments", headers=env["h"]).json()
    return {t["name"]: t for t in rows if t["name"].startswith(schedule_name)}


def test_loan_to_calendar(client, env, db):
    acc = bank_account(client, env, db)
    s = schedule_with_lines(client, env)
    # подсказка — ближайшая строка графика
    d = s["calendar_defaults"]
    nearest = 0 if dt.date.today() <= month(0) else 1
    assert d["first_date"] == month(nearest).isoformat() and d["day"] == 20
    assert d["amounts"] == {"principal": "100000.00", "interest": f"{10000 - nearest * 1000}.00"}

    url = f"/api/debt-schedules/{s['id']}/calendar"
    body = {"first_date": month(0, 15).isoformat(), "day": 15, "amounts": {"principal": "100000", "interest": "9500"},
            "bank_account_id": acc["id"], "cfo_id": env["office"]["id"]}
    assert client.post(url, headers=env["ceo"], json=body).status_code == 403
    assert client.post(url, headers=env["h"], json={**body, "first_date": month(7).isoformat()}).status_code == 422
    resp = client.post(url, headers=env["h"], json=body)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert sorted((t["part"], t["amount"], t["day"]) for t in out["calendar"]) == [
        ("interest", "9500.00", 15), ("principal", "100000.00", 15)]
    assert all(t["valid_to"] == f"{month(5):%Y-%m}-{_last_day(month(5)):02d}" for t in out["calendar"])

    # периодические платежи с заявками на три месяца, статьи — погашение и проценты, договор графика
    terms = periodic(client, env, "Кредит Сбер")
    principal = terms["Кредит Сбер: основной долг"]
    assert principal["article_id"] == env["art"]["Погашение кредитов и займов"]
    assert terms["Кредит Сбер: проценты"]["article_id"] == env["art"]["Уплата процентов по кредитам и займам"]
    assert len(principal["months"]) == 3
    from app.models import PaymentRequest

    reqs = db.query(PaymentRequest).filter_by(periodic_id=principal["id"]).all()
    assert len(reqs) == 3 and all(r.status == "pending" and r.amount == 100000 for r in reqs)
    assert all(r.counterparty_id == env["cp"]["id"] and r.bank_account_id == acc["id"] for r in reqs)

    # график укоротился («4 а») — платежи заканчиваются раньше, лишние заявки уходят
    lines = [{"pay_date": month(i).isoformat(), "principal": "100000", "interest": "1000"} for i in range(2)]
    assert client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=lines).status_code == 200
    detail = client.get(f"/api/debt-schedules/{s['id']}", headers=env["h"]).json()
    assert {t["valid_to"][:7] for t in detail["calendar"]} == {f"{month(1):%Y-%m}"}
    db.expire_all()
    assert db.query(PaymentRequest).filter_by(periodic_id=principal["id"]).count() == 2

    # повторный перенос заменяет; «убрать» — неутверждённые заявки удаляются
    resp = client.post(url, headers=env["h"], json={**body, "amounts": {"principal": "50000", "interest": "0"}})
    assert [t["part"] for t in resp.json()["calendar"]] == ["principal"]
    resp = client.delete(url, headers=env["h"])
    assert resp.status_code == 200 and resp.json()["calendar"] == []
    assert periodic(client, env, "Кредит Сбер") == {}


def _last_day(day: dt.date) -> int:
    import calendar

    return calendar.monthrange(day.year, day.month)[1]


def test_leasing_needs_article(client, env, db):
    s = loan(client, env, kind="leasing", name="Лизинг авто", draw_article_id=None, principal_article_id=None,
             interest_article_id=None, pl_article_id=None).json()
    client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"],
               json=[{"pay_date": month(1).isoformat(), "principal": "30000", "interest": "5000"}])
    s = client.get(f"/api/debt-schedules/{s['id']}", headers=env["h"]).json()
    assert s["calendar_defaults"]["amounts"] == {"payment": "35000.00"}
    resp = client.post(f"/api/debt-schedules/{s['id']}/calendar", headers=env["h"],
                       json={"first_date": month(1).isoformat(), "day": 5, "amounts": {"payment": "35000"}})
    assert resp.status_code == 422 and "статью ДДС" in resp.json()["detail"]


def test_in_budget(client, env):
    year = month(0).year + 1
    version = budget(client, env, year=year)
    s = loan(client, env).json()
    lines = [{"pay_date": f"{year}-01-20", "principal": "100000", "interest": "15000"},
             {"pay_date": f"{year}-02-20", "principal": "100000", "interest": "14000"}]
    client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=lines)
    url = f"/api/debt-schedules/{s['id']}/in-budget"
    assert client.post(url, headers=env["ceo"], json={"in_budget": True}).status_code == 403
    resp = client.post(url, headers=env["h"], json={"in_budget": True})
    assert resp.status_code == 200, resp.text
    assert resp.json()["versions"] == 1 and resp.json()["schedule"]["in_budget"] is True
    assert grid_row(client, env, version, "cf", "Погашение кредитов")["values"] == {
        f"{year}-01": "100000.00", f"{year}-02": "100000.00"}
    # новая пустая версия получает график сама; график изменился — черновики пересчитаны
    empty = client.post(f"/api/budgets/{version['budget_id']}/versions", headers=env["h"], json={"name": "Пустая"}).json()
    assert grid_row(client, env, empty, "cf", "Погашение кредитов")["values"][f"{year}-01"] == "100000.00"
    lines[0]["principal"] = "120000"
    client.put(f"/api/debt-schedules/{s['id']}/lines", headers=env["h"], json=lines)
    for v in (version, empty):
        assert grid_row(client, env, v, "cf", "Погашение кредитов")["values"][f"{year}-01"] == "120000.00"
    # новый бюджет на год получает график, утверждённая версия не меняется при снятии отметки
    assert client.post(f"/api/budget-versions/{version['id']}/approve", headers=env["h"]).status_code == 200
    resp = client.post(url, headers=env["h"], json={"in_budget": False})
    assert resp.json()["versions"] == 0
    assert grid_row(client, env, empty, "cf", "Погашение кредитов") is None
    assert grid_row(client, env, version, "cf", "Погашение кредитов")["values"][f"{year}-01"] == "120000.00"
