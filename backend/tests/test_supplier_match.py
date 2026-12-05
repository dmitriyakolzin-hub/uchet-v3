"""Сопоставление поставщиков из накладных и из оплат (docs/TZ.md, раздел 37, «Детали 29.5»). Данные вымышленные."""

import io
from decimal import Decimal

from openpyxl import load_workbook

from tests.test_closing import env  # noqa: F401
from sqlalchemy import func, select

from tests.test_purchases import ROWS, line, upload, workbook


def test_supplier_match_xlsx(client, env):
    assert upload(client, env, workbook(ROWS), dry_run="false").status_code == 200  # Мельник ООО, Сыровар ИП
    mill = env["post"]("counterparties", {"name": "ООО «Мельник-Юг»", "kind": "legal", "inn": "7703333333"})
    cheese = env["post"]("counterparties", {"name": "Сыроварня Иванова", "kind": "legal", "inn": "7704444444"})
    # оплата «Мельник-Юг» (черновик из выписки) и накладная «Сыроварни» в реестре «ПОСТАВЩИКИ»
    resp = client.post(f"{env['o']}/operations", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": "2026-01-20", "description": "Оплата муки",
        "postings": [{"debit_account_id": env["acc"]["60.01"], "credit_account_id": env["acc"]["51"], "amount": "1500",
                      "debit": {"counterparty": mill["id"]}}]})
    assert resp.status_code == 201, resp.text
    resp = client.post(f"{env['o']}/supplier-invoices", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "counterparty_id": cheese["id"], "number": "5", "doc_date": "2026-01-13",
        "amount": "900"})
    assert resp.status_code == 201, resp.text

    url = f"{env['o']}/purchase-receipts/supplier-match.xlsx"
    resp = client.get(url, headers=env["h"])
    assert resp.status_code == 200, resp.text
    wb = load_workbook(io.BytesIO(resp.content))
    assert wb.sheetnames == ["Сопоставление", "Из накладных", "Из оплат и реестра"]
    match = {r[1]: r for r in wb["Сопоставление"].iter_rows(min_row=2, values_only=True)}
    assert set(match) == {"Мельник ООО", "Сыровар ИП"}
    assert match["Мельник ООО"][5] == "ООО «Мельник-Юг»" and match["Мельник ООО"][6] == 95  # «мельник» внутри названия
    assert match["Сыровар ИП"][5] == "Сыроварня Иванова"
    assert Decimal(str(match["Мельник ООО"][4])) == Decimal("5063.34")
    paid = {r[1]: r for r in wb["Из оплат и реестра"].iter_rows(min_row=2, values_only=True)}
    assert set(paid) == {"ООО «Мельник-Юг»", "Сыроварня Иванова"}
    assert paid["ООО «Мельник-Юг»"][3] == 1 and paid["Сыроварня Иванова"][6] == 1  # накладная из загрузки не считается
    assert wb["Сопоставление"].data_validations.dataValidation[0].formula1.startswith("'Из оплат и реестра'!")

    assert client.get(url, headers=env["ceo"]).status_code == 403
    assert client.get(url, headers=env["other"]).status_code == 404
    assert client.get(url, headers=env["h"], params={"legal_entity_id": 999999}).status_code == 404


def test_supplier_match_apply(client, env, db):
    """Шаг 29.6: файл сопоставления объединяет и переименовывает поставщиков, старые названия запоминаются."""
    from app.models import Counterparty, CounterpartyAlias, PurchaseReceipt, SupplierInvoice

    assert upload(client, env, workbook(ROWS), dry_run="false").status_code == 200
    mill = env["post"]("counterparties", {"name": "ООО «Мельник-Юг»", "kind": "legal", "inn": "7703333333"})
    resp = client.post(f"{env['o']}/operations", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "op_date": "2026-01-20", "description": "Оплата муки",
        "postings": [{"debit_account_id": env["acc"]["60.01"], "credit_account_id": env["acc"]["51"], "amount": "1500",
                      "debit": {"counterparty": mill["id"]}}]})
    assert resp.status_code == 201, resp.text
    wb = load_workbook(io.BytesIO(client.get(f"{env['o']}/purchase-receipts/supplier-match.xlsx", headers=env["h"]).content))
    ws = wb["Сопоставление"]
    for row in ws.iter_rows(min_row=2):
        if row[1].value == "Мельник ООО":
            row[7].value = "ООО «Мельник-Юг»"
        elif row[1].value == "Сыровар ИП":
            row[7].value = "ИП Сыроваров Иван Петрович"
    buf = io.BytesIO()
    wb.save(buf)
    old_mill = db.scalar(select(Counterparty).where(Counterparty.name == "Мельник ООО")).id

    url = f"{env['o']}/supplier-match"
    assert client.post(f"{url}/preview", headers=env["ceo"], content=buf.getvalue()).status_code == 403
    assert client.post(f"{url}/preview", headers=env["h"], content=b"nope").status_code == 422
    resp = client.post(f"{url}/preview", headers=env["h"], content=buf.getvalue())
    assert resp.status_code == 200, resp.text
    rows = {r["source_name"]: r for r in resp.json()["rows"]}
    assert (rows["Мельник ООО"]["action"], rows["Мельник ООО"]["target_id"]) == ("merge", mill["id"])
    assert (rows["Сыровар ИП"]["action"], rows["Сыровар ИП"]["target_name"]) == ("rename", "ИП Сыроваров Иван Петрович")

    resp = client.post(f"{url}/apply", headers=env["h"], json={"rows": list(rows.values())})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["merged"], resp.json()["renamed"], resp.json()["errors"]) == (1, 1, [])
    db.expire_all()
    assert db.get(Counterparty, old_mill) is None
    receipts = db.scalars(select(PurchaseReceipt).where(PurchaseReceipt.counterparty_id == mill["id"])).all()
    assert len(receipts) == 2
    assert db.scalar(select(func.count()).select_from(SupplierInvoice).where(SupplierInvoice.counterparty_id == mill["id"])) == 2
    aliases = {a.name: a.counterparty_id for a in db.scalars(select(CounterpartyAlias))}
    assert aliases["Мельник ООО"] == mill["id"] and "Сыровар ИП" in aliases
    history = client.get(f"{env['o']}/counterparty-merges", headers=env["h"]).json()
    assert {h["action"] for h in history} == {"merge", "rename"}
    assert "приходных накладных: 2" in next(h for h in history if h["action"] == "merge")["details"]

    # повторная загрузка тех же накладных находит поставщиков по старым названиям — новых не заводит
    resp = upload(client, env, workbook(ROWS), dry_run="true")
    assert resp.status_code == 200, resp.text
    assert resp.json()["new_counterparties"] == []
    # новый поставщик подсвечивается; «это существующий контрагент» — запоминается
    other = [line("14.01.2026", "140100", "Мельник Юг (склад)", "04616", "Мука пшеничная в/с", 10, 30, 300)]
    assert upload(client, env, workbook(other), dry_run="true").json()["new_counterparties"] == ["Мельник Юг (склад)"]
    resp = client.post(f"{env['o']}/counterparty-aliases", headers=env["h"],
                       json={"name": "Мельник Юг (склад)", "counterparty_id": mill["id"]})
    assert resp.status_code == 201, resp.text
    assert upload(client, env, workbook(other), dry_run="true").json()["new_counterparties"] == []
    assert client.post(f"{env['o']}/counterparty-aliases", headers=env["h"],
                       json={"name": "ИП Сыроваров Иван Петрович", "counterparty_id": mill["id"]}).status_code == 422
