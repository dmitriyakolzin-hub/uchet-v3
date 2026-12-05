"""Загрузка общего списка имущества, шаг 30.2 (docs/TZ.md, раздел 38, «Детали 30.2»). Файл вымышленный —
повторяет устройство листов «ЛИЗИНГ» и «ОС» файла владельца."""

import base64
import datetime as dt
import io

from openpyxl import Workbook

from app.models import AssetEvent, AssetItem, AssetPledge, Contract
from tests.test_assets import member
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401

LEASING_HEAD = ["№", "Наименование", "Кол-во", "Идентификационный номер", "Инвентарный номер", "Год выпуска",
                "Место нахождения", "Лизингодатель", "Поставщик", "Договор к-продажи", "", "Договор лизинга", "",
                "Акт", "", "Стоимость", "Общая стоимость", "срок п.и.", "инв.№ 1С", "инв.№ ЛД", "Ответственный",
                "адрес перемещения откуда", "дата", "кто", "Проверка для Альфа-Банка"]


def leasing_row(n, name, qty=1, serial="", inv="", place="Магазин", lessor="", supplier="", lease="", lease_date=None,
                price=None, total=None, mol="", moved="", checked=("", "")):
    return [n, name, qty, serial, inv, 2021, place, lessor, supplier, "", None, lease, lease_date, "", None, price,
            total, "5 лет", "", "", mol, moved, *checked, ""]


def workbook() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "ЛИЗИНГ"
    ws.append(LEASING_HEAD)
    ws.append(["", "", "", "", "", "", "", "", "", "№", "дата", "№", "дата", "№", "дата"])
    ws.append(leasing_row(1, "Шкаф холодильный", serial="D1", inv="БП-001412", lessor='ООО "Лизинг Плюс"',
                          lease="Договор аренды с правом выкупа №99", lease_date=dt.date(2022, 6, 1), price=121700,
                          mol="Залог Банк 2 млн 23.04.2025", checked=("29.01.2025", "проверил Эльдар")))
    ws.append(leasing_row(2, "Шкаф холодильный", serial="б/н", inv="БП-001413", lessor="Лизинг Плюс", lease="№ 99",
                          lease_date=dt.date(2022, 6, 2), price=121700, mol="ПК предложение декабрь 2025"))
    ws.append(leasing_row(3, "Печь конвекционная", serial="P7", lease="№99", lease_date=dt.date(2022, 6, 1),
                          price=300000, mol="Иванов", moved="Склад"))  # лизингодатель — по номеру договора
    ws.append(leasing_row(4, "Тестомес", qty=3, lessor="Рассрочка", supplier='ООО "Техно"', total=150000))
    ws.append(leasing_row(5, "Противень", qty=10, place="Цех на Луне", supplier="Рынок", price=100))
    ws.append([])
    os_ = wb.create_sheet("ОС")
    os_.append(["Инвентарная карточка"])
    os_.append(["№", "Наименование объектов основных средств", "Инв. №", "Документ", "Дата принятия",
                "Подразделение", "МОЛ", "Стоимость", "Срок", "", "Остаточная"] + [""] * 6 + ["Основание выбытия"])
    os_.append(["", "", "", "Документ поступления"])
    os_.append([str(i) for i in range(1, 19)])
    os_.append([1, "Витрина кондитерская", "БП-000059", "Поступление 00БП-000790", dt.datetime(2020, 1, 21),
                "Магазин", "Иванов", 52560, 84, "", 10000] + [""] * 7)
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def test_asset_list_import(client, env, db, make_user, headers_for):  # noqa: F811
    o = env["o"]
    raw = workbook()
    _, mol = member(db, make_user, headers_for, env, "mol", "mol")
    url = f"{o}/import/asset-list"
    assert client.post(f"{url}/preview", headers=mol, content=raw).status_code == 403
    assert client.post(f"{url}/preview", headers=env["other"], content=raw).status_code == 404
    assert client.post(f"{url}/preview", headers=env["h"], content=b"not excel").status_code == 422
    employee = env["post"]("employees", {"full_name": "Иванов Иван Иванович"})
    bank = env["post"]("counterparties", {"name": "Банк Залоговый", "kind": "legal", "inn": "7700000002"})

    resp = client.post(f"{url}/preview", headers=env["h"], content=raw)
    assert resp.status_code == 200, resp.text
    p = resp.json()
    assert [(s["key"], s["rows"], s["pieces"]) for s in p["sheets"]] == [("leasing", 5, 16), ("os", 1, 1)]
    places = {x["text"]: x for x in p["places"]}
    assert places["Магазин"]["cfo_id"] == env["shop"]["id"] and places["Цех на Луне"]["cfo_id"] is None
    lessors = {x["text"]: x for x in p["lessors"]}
    assert lessors['ООО "Лизинг Плюс"']["count"] == 3  # «Лизинг Плюс» и по номеру договора — тот же
    assert (lessors['ООО "Лизинг Плюс"']["kind"], lessors["Рассрочка"]["kind"]) == ("leasing", "own")
    suppliers = {x["text"]: x["action"] for x in p["suppliers"]}
    assert suppliers == {'ООО "Техно"': "create", "Рынок": "note"}
    assert {x["text"]: x["employee_id"] for x in p["employees"]} == {"Иванов": employee["id"]}
    pledges = {x["text"]: x for x in p["pledges"]}
    assert pledges["Залог Банк 2 млн 23.04.2025"]["action"] == "create"
    assert pledges["Залог Банк 2 млн 23.04.2025"]["amount"] == "2000000.00"
    assert pledges["ПК предложение декабрь 2025"]["action"] == "skip"
    assert [(c["number"], c["count"], c["date"], c["dates"]) for c in p["contracts"]] == [("99", 3, "2022-06-01", 2)]
    assert {m["name"]: m["split"] for m in p["multi"]} == {"Тестомес": True, "Противень": False}
    assert p["existing"] == 0

    mapping = {
        "file_b64": base64.b64encode(raw).decode(),
        "sheets": {"leasing": {"load": True, "legal_entity_id": env["le"].id},
                   "os": {"load": True, "legal_entity_id": env["le"].id}},
        "places": {x["key"]: {"cfo_id": x["cfo_id"], "warehouse_id": x["warehouse_id"]} for x in p["places"]},
        "lessors": {x["key"]: {"kind": x["kind"], "counterparty_id": x["counterparty_id"],
                               "create_name": x["create_name"]} for x in p["lessors"]},
        "suppliers": {x["key"]: {"action": x["action"], "counterparty_id": x["counterparty_id"],
                                 "create_name": x["create_name"]} for x in p["suppliers"]},
        "employees": {x["key"]: x["employee_id"] for x in p["employees"]},
        "pledges": {x["key"]: {**x, "counterparty_id": bank["id"]} for x in p["pledges"]},
        "split": [m["key"] for m in p["multi"] if m["split"]],
    }
    for x in mapping["pledges"].values():
        for extra in ("key", "text", "count"):
            x.pop(extra)
    before = db.query(AssetItem).count()
    resp = client.post(url, headers=env["h"], json={**mapping, "dry_run": True})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["created"], resp.json()["cards"], resp.json()["pieces"]) == (8, 8, 17)
    db.expire_all()
    assert db.query(AssetItem).count() == before

    resp = client.post(url, headers=env["h"], json=mapping)
    assert resp.status_code == 200, resp.text
    r = resp.json()
    assert (r["created"], r["counterparties"], r["contracts"], r["pledges"], r["errors"]) == (8, 2, 1, 1, [])
    db.expire_all()
    loaded = {i.name: i for i in db.query(AssetItem).filter(AssetItem.import_key.isnot(None))}
    fridge = db.query(AssetItem).filter_by(accounting_number="БП-001412").one()
    contract = db.get(Contract, fridge.lease_contract_id)
    assert (contract.kind, contract.number, contract.contract_date, contract.name) == \
        ("leasing", "99", dt.date(2022, 6, 1), "Аренда с правом выкупа")
    assert (fridge.ownership, fridge.status, fridge.cfo_id, fridge.year_made) == ("leasing", "in_use", env["shop"]["id"], 2021)
    assert db.get(AssetPledge, fridge.pledge_id).amount == 2000000
    second = db.query(AssetItem).filter_by(accounting_number="БП-001413").one()
    assert (second.serial_number, second.pledge_id, second.lease_contract_id) == ("", None, contract.id)
    oven = loaded["Печь конвекционная"]
    assert (oven.lease_contract_id, oven.employee_id) == (contract.id, employee["id"]) and "Откуда: Склад" in oven.note
    mixers = db.query(AssetItem).filter_by(name="Тестомес").all()
    assert sorted((m.quantity, m.purchase_price, m.ownership) for m in mixers) == [(1, 50000, "own")] * 3
    assert mixers[0].supplier_id is not None and "Лизингодатель / источник в файле: Рассрочка" in mixers[0].note
    trays = loaded["Противень"]
    assert (trays.quantity, trays.status, trays.supplier_id) == (10, "stock", None)
    assert "Место в файле: Цех на Луне" in trays.note and "Поставщик в файле: Рынок" in trays.note
    showcase = loaded["Витрина кондитерская"]
    assert (showcase.accounting, showcase.accounted_on, showcase.purchase_price) == ("earlier", dt.date(2020, 1, 21), 52560)
    actions = [e.action for e in db.query(AssetEvent).filter_by(item_id=fridge.id).order_by(AssetEvent.id)]
    assert actions == ["imported", "checked"]

    # повтор: ничего нового; с «обновить» — меняет и пишет историю
    resp = client.post(url, headers=env["h"], json=mapping)
    assert (resp.json()["created"], resp.json()["skipped"], resp.json()["contracts"]) == (0, 8, 0)
    mapping["places"][next(k for k in mapping["places"] if k == "цех на луне")]["cfo_id"] = env["office"]["id"]
    resp = client.post(url, headers=env["h"], json={**mapping, "update_existing": True})
    assert (resp.json()["created"], resp.json()["updated"]) == (0, 8)
    db.expire_all()
    trays = db.get(AssetItem, trays.id)
    assert trays.cfo_id == env["office"]["id"] and "Место в файле" not in trays.note
    assert "место:" in db.query(AssetEvent).filter_by(item_id=trays.id).order_by(AssetEvent.id.desc()).first().details

    # лизингодатель без контрагента — ошибка
    bad = {**mapping, "lessors": {k: {**v, "counterparty_id": None, "create_name": ""}
                                  for k, v in mapping["lessors"].items()}}
    assert client.post(url, headers=env["h"], json=bad).status_code == 422
