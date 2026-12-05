"""«Закупки → Товары» (docs/TZ.md, раздел 37, «Детали 29.2»). Данные вымышленные."""

import io
from decimal import Decimal

from openpyxl import load_workbook

from tests.test_closing import env  # noqa: F401
from tests.test_purchases import line, upload, workbook

ROWS = [
    line("12.01.2026", "1001", "Мельник ООО", "04616", "Мука", 100, 1425, 2850, tare="мешок 50 кг", tare_qty=50),
    line("20.01.2026", "1002", "Зерно ИП", "04616", "Мука", 50, 32, 1600, warehouse="Склад Фасовка"),
    line("20.01.2026", "1002", "Зерно ИП", "04617", "Соль", 10, 0, 0, warehouse="Склад Фасовка"),  # нулевая
    line("05.02.2026", "1003", "Мельник ООО", "04616", "Мука", 100, 30, 3000),
    line("05.02.2026", "1003", "Мельник ООО", "04617", "Соль", 20, 15, 300),
]
PERIOD = {"date_from": "2026-01-01", "date_to": "2026-03-31"}


def test_items_report(client, env):
    assert upload(client, env, workbook(ROWS), dry_run="false").status_code == 200
    url = f"{env['o']}/purchases/items"
    resp = client.get(url, headers=env["h"], params=PERIOD)
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert r["months"] == ["2026-01", "2026-02", "2026-03"] and Decimal(r["amount"]) == Decimal("7750") and r["lines"] == 5
    rows = {x["key"]: x for x in r["rows"]}
    flour = next(x for x in r["rows"] if x["name"] == "Мука" and x["parent"] is None)
    # 250 кг на 7450 ₽: средняя 29,80; мин. 28,50 (мешок пересчитан в кг), макс. 32, последняя 30
    assert Decimal(flour["quantity"]) == 250 and Decimal(flour["avg_price"]) == Decimal("29.80")
    assert Decimal(flour["min_price"]) == Decimal("28.50") and Decimal(flour["max_price"]) == 32
    assert Decimal(flour["last_price"]) == 30 and flour["suppliers"] == 2 and flour["supplier"] == ""
    jan = flour["months"]["2026-01"]
    assert Decimal(jan["quantity"]) == 150 and Decimal(jan["price"]) == Decimal("29.67")
    children = [x for x in r["rows"] if x["parent"] == flour["key"]]
    assert [x["name"] for x in children] == ["Мельник ООО", "Зерно ИП"]
    salt = next(x for x in r["rows"] if x["name"] == "Соль")
    # нулевая строка — в количество, но не в цену
    assert Decimal(salt["quantity"]) == 30 and Decimal(salt["avg_price"]) == 15
    assert Decimal(salt["months"]["2026-01"]["quantity"]) == 10 and salt["months"]["2026-01"]["price"] is None
    assert salt["suppliers"] == 2
    assert len(rows) == len(r["rows"])

    by_sup = client.get(url, headers=env["h"], params={**PERIOD, "group": "supplier"}).json()
    top = [x for x in by_sup["rows"] if x["parent"] is None]
    assert [x["name"] for x in top] == ["Мельник ООО", "Зерно ИП"] and top[0]["quantity"] is None
    assert Decimal(top[0]["amount"]) == Decimal("6150")
    by_wh = client.get(url, headers=env["h"], params={**PERIOD, "group": "warehouse"}).json()
    assert {x["name"] for x in by_wh["rows"] if x["parent"] is None} == {"Склад Основной", "Склад Фасовка"}
    found = client.get(url, headers=env["h"], params={**PERIOD, "q": "сол"}).json()
    assert [x["name"] for x in found["rows"] if x["parent"] is None] == ["Соль"]
    one = client.get(url, headers=env["h"], params={**PERIOD, "q": "сол", "date_from": "2026-02-01"}).json()
    assert len(one["rows"]) == 1 and one["rows"][0]["supplier"] == "Мельник ООО"  # один поставщик — без вложенных

    detail = client.get(f"{url}/{flour['nomenclature_id']}", headers=env["h"], params=PERIOD).json()
    assert detail["name"] == "Мука" and detail["unit"] == "кг" and len(detail["suppliers"]) == 2
    assert [x["number"] for x in detail["lines"]] == ["1003", "1002", "1001"]  # новые сверху
    assert Decimal(detail["total"]["avg_price"]) == Decimal("29.80")

    xlsx = client.get(f"{url}.xlsx", headers=env["h"], params={**PERIOD, "value": "quantity"})
    assert xlsx.status_code == 200
    ws = load_workbook(io.BytesIO(xlsx.content)).active
    assert any(c.value == "Мука" for c in ws["A"])

    assert client.get(url, headers=env["head"], params=PERIOD).status_code == 403
    assert client.get(url, headers=env["other"], params=PERIOD).status_code == 404
    assert client.get(url, headers=env["h"], params={**PERIOD, "group": "x"}).status_code == 422
    assert client.get(f"{url}/999999", headers=env["h"], params=PERIOD).status_code == 404


def test_price_anomalies(client, env):
    rows = [
        line("10.12.2025", "900", "Мельник ООО", "04616", "Мука", 100, 20, 2000),  # до периода — только база
        line("15.01.2026", "901", "Мельник ООО", "04616", "Мука", 100, 21, 2100),  # +5 % — не аномалия
        line("16.01.2026", "902", "Зерно ИП", "04616", "Мука", 10, 30, 300),  # +50 % к декабрю
        line("05.02.2026", "903", "Мельник ООО", "04616", "Мука", 100, 17, 1700),  # к (2000+2100+300)/210 = 20,95: −18,9 %
        line("05.02.2026", "903", "Мельник ООО", "04617", "Соль", 5, 10, 50),  # нет истории — не сравнивается
    ]
    assert upload(client, env, workbook(rows), dry_run="false").status_code == 200
    url = f"{env['o']}/purchases"
    r = client.get(f"{url}/anomalies", headers=env["h"], params=PERIOD).json()
    got = [(a["number"], a["dev"]) for a in r["anomalies"]]
    assert got == [("903", "-18.9"), ("902", "50.0")], got
    assert Decimal(r["overpay"]) == Decimal("100.00") and Decimal(r["savings"]) == Decimal("-395.00")
    # порог 60 % — ничего; 3 % — и строка «+5 %»
    assert client.get(f"{url}/anomalies", headers=env["h"], params={**PERIOD, "threshold": 60}).json()["anomalies"] == []
    assert len(client.get(f"{url}/anomalies", headers=env["h"], params={**PERIOD, "threshold": 3}).json()["anomalies"]) == 3
    assert client.get(f"{url}/anomalies", headers=env["h"], params={**PERIOD, "threshold": 0}).status_code == 422

    items = client.get(f"{url}/items", headers=env["h"], params=PERIOD).json()
    flour = next(x for x in items["rows"] if x["name"] == "Мука" and x["parent"] is None)
    # декабрь в таблицу не входит, но даёт базу январю: 2400/110 = 21,82 к 20 → +9,1 %
    assert Decimal(flour["quantity"]) == 210 and "2025-12" not in flour["months"]
    jan = flour["months"]["2026-01"]
    assert jan["base"] == "20.00" and jan["dev"] == "9.1" and jan["anomaly"] is False
    feb = flour["months"]["2026-02"]
    assert feb["dev"] == "-18.9" and feb["anomaly"] is True
    detail = client.get(f"{url}/items/{flour['nomenclature_id']}", headers=env["h"], params=PERIOD).json()
    assert [x["anomaly"] for x in detail["lines"]] == [True, True, False]
