"""Приходные накладные поставщиков (docs/TZ.md, раздел 37, «Детали 29.1»). Данные вымышленные."""

import datetime as dt
import io
from decimal import Decimal

from openpyxl import Workbook

from tests.test_closing import env  # noqa: F401

HEADER = ["Дата", "Номер", "Вход. номер", "Вход. дата", "Поставщик (код)", "Поставщик (наименование)",
          "Сотрудник (наименование)", "Склад (наименование)", "Счет-фактура", "Номенклатура (код)",
          "Номенклатура (наименование)", "Количество", "Цена с НДС", "Сумма с НДС", "Сумма НДС", "Ставка НДС",
          "Тип номенклатуры (название)", "Единица измерения (название)", "Номенклатура поставщика (название)",
          "Тара (название)", "Количество в таре"]


def line(date, number, supplier, code, item, qty, price, amount, unit="кг", warehouse="Склад Основной",
         in_number="7", tare=None, tare_qty=None):
    return [f"{date} 09:00:00", number, in_number, date, "1", supplier, None, warehouse, None, code, item, qty, price,
            amount, 0, 0, "товар", unit, None, tare, tare_qty]


def workbook(rows, total=True):
    """Как выгрузка учётной программы: заголовок отчёта, пустая строка, шапка, строки, итоги без даты."""
    wb = Workbook()
    ws = wb.active
    ws.title = "Образ Приходная накладная"
    ws.append(["Образ: Приходная накладная"])
    ws.append(["За период: с 01.01.2026 по 31.01.2026 "])
    ws.append([])
    ws.append(HEADER)
    for row in rows:
        ws.append(row)
    if total:
        ws.append([None] * 11 + [999, 999, 999, 0])
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


ROWS = [
    line("12.01.2026", "140086", "Мельник ООО", "04616", "Мука пшеничная в/с", 100, 1425, 2850, tare="мешок 50 кг",
         tare_qty=50),
    line("12.01.2026", "140086", "Мельник ООО", "03395", "Маргарин 0,25", 18, 39.63, 713.34),
    line("13.01.2026", "140099", "Сыровар ИП", "07207", "Скаморца", 24.925, 0, 0, warehouse="Склад Фасовка"),
    line("13.01.2026", "140099", "Мельник ООО", "04616", "Мука пшеничная в/с", 50, 30, 1500),  # тот же № — другой
]


def upload(client, env, raw, **params):
    resp = client.post(f"{env['o']}/purchase-receipts/import",
                       params={"legal_entity_id": env["le"].id, **params},
                       headers={**env["h"], "Content-Type": "application/octet-stream"}, content=raw)
    return resp


def test_import_preview_then_load(client, env, db):
    from app.models import Nomenclature, Operation, PurchaseReceipt, SupplierInvoice, Warehouse

    raw = workbook(ROWS)
    preview = upload(client, env, raw)
    assert preview.status_code == 200, preview.text
    p = preview.json()
    assert p["dry_run"] and p["documents"] == 3 and p["created"] == 3 and p["rows"] == 4, p
    assert sorted(p["new_counterparties"]) == ["Мельник ООО", "Сыровар ИП"] and len(p["new_items"]) == 3
    assert sorted(p["new_warehouses"]) == ["Склад Основной", "Склад Фасовка"] and p["errors"] == []
    assert db.query(PurchaseReceipt).count() == 0 and db.query(Nomenclature).count() == 0  # проверка ничего не пишет

    resp = upload(client, env, raw, dry_run="false", post="true")
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert r["created"] == 3 and r["lines"] == 4 and r["zero_lines"] == 1 and Decimal(r["amount"]) == Decimal("5063.34")
    # нулевая накладная (сыр) — без операции и без накладной в календаре
    assert r["operations"] == 2 and r["posted"] == 2 and r["invoices_created"] == 2, r
    flour = db.query(Nomenclature).filter_by(article="04616").one()
    assert flour.kind == "material" and db.query(Warehouse).count() == 2

    receipts = client.get(f"{env['o']}/purchase-receipts", headers=env["h"]).json()
    assert receipts["total"] == 3 and Decimal(receipts["amount"]) == Decimal("5063.34")
    first = next(x for x in receipts["receipts"] if x["number"] == "140086")
    detail = client.get(f"/api/purchase-receipts/{first['id']}", headers=env["h"]).json()
    by_code = {x["article"]: x for x in detail["items"]}
    # цена в файле — за мешок 50 кг; в реестре — за кг
    assert Decimal(by_code["04616"]["price"]) == Decimal("28.5") and Decimal(by_code["04616"]["file_price"]) == 1425
    assert by_code["04616"]["tare"] == "мешок 50 кг" and detail["operation_status"] == "posted"
    op = db.get(Operation, first["operation_id"])
    assert len(op.postings) == 2 and op.postings[0].quantity == Decimal("100.000")
    assert op.postings[0].dt_nomenclature_id == flour.id and op.postings[0].ct_counterparty_id is not None
    inv = db.query(SupplierInvoice).filter_by(number="140086").one()
    assert inv.amount == Decimal("3563.34") and inv.doc_date == dt.date(2026, 1, 12)

    # оборотка: Дт 10 = сумма накладных с суммой
    osv = client.get(f"{env['o']}/reports/osv", headers=env["h"],
                     params={"date_from": "2026-01-01", "date_to": "2026-01-31"}).json()
    row10 = next(x for x in osv["rows"] if x["code"] == "10")
    assert Decimal(row10["debit"]) == Decimal("5063.34")

    # повтор того же файла — без изменений
    again = upload(client, env, raw, dry_run="false").json()
    assert again["unchanged"] == 3 and again["created"] == 0 and again["operations"] == 0
    # изменили строку — накладная заменяется, проведённая операция перепроводится, сумма в календаре меняется
    changed = [*ROWS[:1], line("12.01.2026", "140086", "Мельник ООО", "03395", "Маргарин 0,25", 20, 39.63, 792.6),
               *ROWS[2:]]
    upd = upload(client, env, workbook(changed), dry_run="false").json()
    assert upd["updated"] == 1 and upd["unchanged"] == 2 and upd["posted"] == 1 and upd["operations"] == 0, upd
    db.expire_all()
    assert db.query(SupplierInvoice).filter_by(number="140086").one().amount == Decimal("3642.60")
    assert db.get(Operation, first["operation_id"]).status == "posted"
    assert db.query(PurchaseReceipt).count() == 3


def test_links_supplier_register_and_errors(client, env, db):
    from app.models import SupplierInvoice

    cp = env["post"]("counterparties", {"name": "ООО «Мельник»", "kind": "legal", "inn": "7703333333"})
    reg = client.post(f"{env['o']}/supplier-invoices", headers=env["h"], json={
        "legal_entity_id": env["le"].id, "counterparty_id": cp["id"], "number": "7", "doc_date": "2026-01-12",
        "amount": "3563.34"})
    assert reg.status_code == 201, reg.text
    rows = [*ROWS[:2], line("bad", "1", "Мельник ООО", "1", "Х", 1, 1, 1),
            line("14.01.2026", "140100", "Мельник ООО", "05000", "Соль", 1, 10, 10, unit="бочка")]
    r = upload(client, env, workbook(rows), dry_run="false").json()
    # поставщик найден по наименованию без «ООО» и кавычек, накладная из реестра привязана, а не задвоена
    assert r["new_counterparties"] == [] and r["invoices_linked"] == 1 and r["invoices_created"] == 0, r
    assert db.query(SupplierInvoice).count() == 1
    assert len(r["errors"]) == 2 and "Дата" in r["errors"][0][1] and "бочка" in r["errors"][1][1], r["errors"]
    assert r["operations"] == 1 and r["posted"] == 0  # без флажка — черновик


def test_delete_and_access(client, env, db):
    from app.models import Operation, SupplierInvoice

    upload(client, env, workbook(ROWS[:2]), dry_run="false", post="true")
    rec = client.get(f"{env['o']}/purchase-receipts", headers=env["h"]).json()["receipts"][0]
    assert client.get(f"{env['o']}/purchase-receipts", headers=env["head"]).status_code == 403
    assert client.get(f"{env['o']}/purchase-receipts", headers=env["other"]).status_code == 404
    assert client.get(f"{env['o']}/purchase-receipts", headers=env["ceo"]).status_code == 200
    assert upload(client, {**env, "h": env["ceo"]}, workbook(ROWS)).status_code == 403
    resp = client.delete(f"/api/purchase-receipts/{rec['id']}", headers=env["h"])
    assert resp.status_code == 422 and "проведена" in resp.json()["detail"]
    op_id = rec["operation_id"]
    assert client.post(f"/api/operations/{op_id}/unpost", headers=env["h"]).status_code == 200
    assert client.delete(f"/api/purchase-receipts/{rec['id']}", headers=env["h"]).status_code == 204
    db.expire_all()
    assert db.query(Operation).filter_by(id=op_id).count() == 0 and db.query(SupplierInvoice).count() == 0


def test_bad_file(client, env):
    resp = upload(client, env, b"not excel")
    assert resp.status_code == 422 and "Excel" in resp.json()["detail"]
    wb = Workbook()
    wb.active.append(["Дата", "Номер", "Номенклатура (наименование)"])
    out = io.BytesIO()
    wb.save(out)
    resp = upload(client, env, out.getvalue())
    assert resp.status_code == 422 and "Количество" in resp.json()["detail"]


def test_scan_and_month(client, env, db):
    from app.models import PurchaseReceipt

    rows = [*ROWS[:2], line("03.02.2026", "140500", "Мельник ООО", "04616", "Мука пшеничная в/с", 10, 30, 300)]
    raw = workbook(rows)
    resp = client.post(f"{env['o']}/purchase-receipts/scan", headers={**env["h"], "Content-Type": "application/octet-stream"},
                       content=raw)
    assert resp.status_code == 200, resp.text
    scan = resp.json()
    assert [(m["month"], m["documents"], m["rows"]) for m in scan["months"]] == [("2026-01", 1, 2), ("2026-02", 1, 1)]
    assert scan["errors"] == []  # строка итогов без номера и поставщика пропускается
    r = upload(client, env, raw, dry_run="false", month="2026-02").json()
    assert r["created"] == 1 and r["rows"] == 1
    assert db.query(PurchaseReceipt).one().number == "140500"
    assert upload(client, env, raw, month="2026-2").status_code == 422
