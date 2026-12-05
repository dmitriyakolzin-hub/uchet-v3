"""Сопоставление поставщиков из накладных и из оплат (docs/TZ.md, раздел 37, «Детали 29.5»). Данные вымышленные."""

import io
from decimal import Decimal

from openpyxl import load_workbook

from tests.test_closing import env  # noqa: F401
from tests.test_purchases import ROWS, upload, workbook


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
