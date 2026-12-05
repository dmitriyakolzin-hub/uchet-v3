"""Сводка кредитов и лизинга (docs/TZ.md, раздел 39, «Детали 31.1»): разбор файла, оплаты по договорам (договор
в операции, номер в назначении, единственный договор, ручное назначение), прогноз от остатка сводки, запись
договоров и графиков, договор в операциях, повторная загрузка. Данные вымышленные."""

import datetime as dt
import io

import openpyxl

from tests.test_closing import env  # noqa: F401
from tests.test_debt_finder import months_ago, setup


def pay(client, env, x, day, debit, amount, article, party, description, contract=None):
    accounts = {a["code"]: a for a in client.get("/api/accounts", headers=env["h"]).json()}
    kinds = set(accounts[debit]["analytics"])
    debit_side = {k: v for k, v in {"counterparty": party, "contract": contract, "cfo": env["office"]["id"]}.items()
                  if k in kinds and v is not None}
    credit_kinds = set(accounts["51"]["analytics"])
    credit_side = {k: v for k, v in {"bank_account": x["ba"]["id"], "cash_flow_item": article}.items()
                   if k in credit_kinds}
    resp = client.post(f"{env['o']}/operations?post=true", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": day, "article_id": article, "description": description,
        "postings": [{"debit_account_id": env["acc"][debit], "credit_account_id": env["acc"]["51"], "amount": amount,
                      "debit": debit_side, "credit": credit_side}]})
    assert resp.status_code == 201, resp.text
    return resp.json()


def summary_file(as_of: dt.date, end: dt.date) -> bytes:
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "КРЕДИТЫ"
    ws.append([])
    ws.append([f"Расшифровка долгосрочных обязательств: по состоянию на {as_of:%d.%m.%Y}"])
    ws.append([])
    ws.append(["Наименование банка/займодавца", "№ кредитного договора/договора займа", "Дата кредитного договора",
               "Остаток по кредитному договору", "Дата погашения кредитного договора", "Проценты по кредитам (февраль)",
               "Погашение основного долга по кредитам (декабрь)"])
    ws.append(["ПАО СБЕРБАНК", "N7777-1", dt.datetime(2025, 1, 10), 300000, end, 2000, 100000])
    ws.append(["ИТОГО:", None, None, 300000])
    ls = wb.create_sheet("ЛИЗИНГИ")
    ls.append([])
    ls.append([f"Расшифровка (лизинговые обязательства): по состоянию на {as_of:%d.%m.%Y}"])
    ls.append([])
    ls.append(["Наименование лизингодателя", "№, дата и предмет договора", "Сумма договора", "Остаток Задолженности",
               "Ежемесячный платеж", "Дата погашения задолженности"])
    ls.append(['ООО "АЛЬФА"', "№Л-5 от 01.02.2025", 500000, 90000, 30000, end])
    ls.append(['ООО "АЛЬФА"', "№Л-7 от 01.03.2025", 300000, 60000, 20000, end])
    ls.append(["ИТОГО:", None, 800000, 150000, 50000])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_debt_summary(client, env, db):
    from app.models import Contract, DebtSchedule, Posting

    x = setup(client, env, db)
    art = env["art"]
    lease_art = x["lease_art"]["id"]
    as_of = dt.date.fromisoformat(months_ago(2, 1))
    end = dt.datetime(dt.date.today().year + 2, 6, 30)
    # Л-5: договор в операции; Л-7: номер в назначении; пени — не разобрать (у «Альфы» два договора)
    for n in (3, 2, 1):
        pay(client, env, x, months_ago(n, 15), "76", "30000", lease_art, x["lessor"]["id"], "Лизинг", x["lease"]["id"])
    for n in (2, 1):
        pay(client, env, x, months_ago(n, 16), "76", "20000", lease_art, x["lessor"]["id"],
            "Оплата по договору лизинга № Л-7 от 01.03.2025, в т.ч. НДС")
    fine = pay(client, env, x, months_ago(1, 20), "76", "5000", lease_art, x["lessor"]["id"], "Пени")
    for n in (2, 1):
        pay(client, env, x, months_ago(n, 10), "66", "100000", art["Погашение кредитов и займов"], x["sber"]["id"],
            "Погашение основного долга по договору 7777-1")
        pay(client, env, x, months_ago(n, 10), "66", "2000", art["Уплата процентов по кредитам и займам"],
            x["sber"]["id"], "Проценты по договору 7777-1")

    url = f"{env['o']}/debt-summary"
    raw = summary_file(as_of, end)
    assert client.post(f"{url}/parse", headers=env["ceo"], content=raw).status_code == 403
    assert client.post(f"{url}/parse", headers=env["h"], content=b"nope").status_code == 422
    resp = client.post(f"{url}/parse", headers=env["h"], content=raw)
    assert resp.status_code == 200, resp.text
    parsed = resp.json()
    rows = {r["number"]: r for r in parsed["rows"]}
    assert set(rows) == {"7777-1", "Л-5", "Л-7"}
    assert rows["Л-7"]["contract_date"] == "2025-03-01" and rows["Л-7"]["payment"] == "20000.00"
    assert rows["7777-1"]["kind"] == "loan" and rows["7777-1"]["payment"] == "100000.00"
    assert rows["7777-1"]["as_of"] == as_of.isoformat()

    body = {"legal_entity_id": env["le"].id, "date_from": months_ago(11, 1), "rows": parsed["rows"]}
    resp = client.post(f"{url}/match", headers=env["h"], json=body)
    assert resp.status_code == 200, resp.text
    match = resp.json()
    parties = {p["name"]: p for p in match["parties"]}
    assert parties['ООО "АЛЬФА"']["counterparty_id"] == x["lessor"]["id"] and parties['ООО "АЛЬФА"']["auto"]
    assert parties["ПАО СБЕРБАНК"]["counterparty_id"] == x["sber"]["id"]
    out = {r["number"]: r for r in match["rows"]}
    assert out["Л-5"]["contract_id"] == x["lease"]["id"] and out["Л-5"]["payments"] == 3
    assert out["Л-5"]["remaining"] == "30000.00"  # 90 000 на дату сводки − два платежа после неё
    assert sum(float(f["principal"]) for f in out["Л-5"]["forecast"]) == 30000
    assert out["Л-7"]["contract_id"] is None and out["Л-7"]["payments"] == 2 and out["Л-7"]["remaining"] == "20000.00"
    assert out["7777-1"]["payments"] == 4 and out["7777-1"]["remaining"] == "100000.00"
    loan_forecast = out["7777-1"]["forecast"]
    assert [f["principal"] for f in loan_forecast] == ["100000.00"] and float(loan_forecast[0]["interest"]) > 0
    assert [(u["op_number"], u["reason"]) for u in match["unmatched"]] == [(fine["number"], "номер договора не найден")]

    # «Пени» — ни к какому договору; записываем
    posting_id = match["unmatched"][0]["posting_id"]
    body |= {"assignments": {str(posting_id): ""}, "selected": [r["key"] for r in parsed["rows"]], "stamp": True}
    assert client.post(f"{url}/apply", headers=env["ceo"], json=body).status_code == 403
    resp = client.post(f"{url}/apply", headers=env["h"], json=body)
    assert resp.status_code == 200, resp.text
    result = resp.json()
    assert (result["counterparties"], result["contracts"], result["created"], result["updated"]) == (0, 2, 3, 0)
    assert result["stamped"] == 6 and result["errors"] == []  # 2 по Л-7 и 4 по кредиту
    db.expire_all()
    l7 = db.query(Contract).filter_by(number="Л-7").one()
    assert l7.kind == "leasing" and l7.contract_date == dt.date(2025, 3, 1)
    assert db.query(Posting).filter_by(dt_contract_id=l7.id).count() == 2
    assert db.get(Posting, posting_id).dt_contract_id is None
    schedules = {s.contract_id: s for s in db.query(DebtSchedule)}
    s7 = schedules[l7.id]
    assert sum(ln.principal for ln in s7.lines) == 40000 + 20000 and s7.kind == "leasing"
    assert sum(ln.principal for ln in schedules[x["lease"]["id"]].lines) == 90000 + 30000

    # повтор: графики обновляются, договоры не дублируются
    resp = client.post(f"{url}/apply", headers=env["h"], json=body)
    assert resp.status_code == 200, resp.text
    assert (resp.json()["contracts"], resp.json()["created"], resp.json()["updated"], resp.json()["stamped"]) == (0, 0, 3, 0)
