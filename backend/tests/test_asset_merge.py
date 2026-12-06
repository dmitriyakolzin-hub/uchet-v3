"""Объединение карточек имущества и разнесение мест по ЦФО, шаг 30.3 (docs/TZ.md, раздел 38, «Детали 30.3»).
Файл вымышленный — повторяет ошибки файла владельца: «Стоимость» — сумма договора, места не совпадают с ЦФО."""

import base64
import io

from openpyxl import Workbook

from app.models import AssetEvent, AssetItem, AssetItemFile
from tests.test_asset_list_import import LEASING_HEAD, leasing_row
from tests.test_assets import member
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401

SUM = 6875904.63  # сумма договора в колонке «Стоимость» у разных наименований


def workbook() -> bytes:
    wb = Workbook()
    ws = wb.active
    ws.title = "ЛИЗИНГ"
    ws.append(LEASING_HEAD)
    ws.append(["", "", "", "", "", "", "", "", "", "№", "дата", "№", "дата", "№", "дата"])
    ws.append(leasing_row(1, "Противень перфорированный", qty=5, place="г. Город, ул. Пекарская, д.5", price=SUM))
    ws.append(leasing_row(2, "Шпилька под противни", qty=2, place="Пекарская 5", price=SUM))
    ws.append(leasing_row(3, "Уголок труба", qty=6, place="склад Север", price=SUM + 2))
    ws.append(leasing_row(4, "Лист для печи", qty=20, place="Магазин", price=60000, total=90000))
    ws.append(leasing_row(5, "Витрина", qty=3, place="Луна", price=90000))
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def load(client, env, raw, split_all=False):
    url = f"{env['o']}/import/asset-list"
    p = client.post(f"{url}/preview", headers=env["h"], content=raw).json()
    mapping = {
        "file_b64": base64.b64encode(raw).decode(),
        "sheets": {"leasing": {"load": True, "legal_entity_id": env["le"].id}},
        "places": {x["key"]: {"cfo_id": None, "warehouse_id": None} for x in p["places"]},
        "lessors": {}, "suppliers": {}, "employees": {}, "pledges": {},
        "split": [m["key"] for m in p["multi"] if split_all or m["split"]],
    }
    resp = client.post(url, headers=env["h"], json=mapping)
    assert resp.status_code == 200, resp.text
    return p, resp.json()


def test_import_prices_and_places(client, env, db):  # noqa: F811
    bakery = env["post"]("cfos", {"name": "Пекарская 5"})
    north = env["post"]("warehouses", {"name": "Склад Север"})
    p, _ = load(client, env, workbook())
    multi = {m["name"]: m for m in p["multi"]}
    # сумма договора у трёх наименований — не цена; «Стоимость» больше общей стоимости — за всю строку
    assert multi["Противень перфорированный"]["price"] is None and not multi["Противень перфорированный"]["split"]
    assert multi["Лист для печи"]["price"] == "3000.00" and not multi["Лист для печи"]["split"]
    assert multi["Витрина"]["split"]  # дорогая, мало штук — по карточке на штуку
    places = {x["text"]: x for x in p["places"]}
    assert places["г. Город, ул. Пекарская, д.5"]["cfo_id"] == bakery["id"]
    assert places["Пекарская 5"]["exact"] and places["Пекарская 5"]["cfo_id"] == bakery["id"]
    assert places["склад Север"]["warehouse_id"] == north["id"] and places["склад Север"]["cfo_id"] is None
    assert places["Луна"]["cfo_id"] is None
    db.expire_all()
    tray = db.query(AssetItem).filter_by(name="Противень перфорированный").one()
    assert tray.purchase_price is None and tray.quantity == 5 and "сумма договора" in tray.note


def test_merge_split_and_places(client, env, db, make_user, headers_for):  # noqa: F811
    o = env["o"]
    raw = workbook()
    load(client, env, raw, split_all=True)  # как в 30.2: дорогие строки разбиты по штукам
    _, mol = member(db, make_user, headers_for, env, "mol", "mol")
    assert client.get(f"{o}/asset-items/split-groups", headers=mol).status_code == 403
    resp = client.get(f"{o}/asset-items/split-groups", headers=env["h"])
    assert resp.status_code == 200, resp.text
    groups = {g["name"]: g for g in resp.json()}
    assert set(groups) == {"Противень перфорированный", "Шпилька под противни", "Уголок труба", "Лист для печи",
                           "Витрина"}
    tray = groups["Противень перфорированный"]
    assert (tray["cards"], tray["quantity"], tray["price_flag"], tray["problems"]) == (5, 5, False, [])
    assert not groups["Витрина"]["price_flag"]

    # файл и история с разбитой карточки переходят в оставшуюся
    items = db.query(AssetItem).filter_by(name="Шпилька под противни").order_by(AssetItem.number).all()
    db.add(AssetItemFile(item_id=items[1].id, filename="фото.jpg", content_type="image/jpeg", size=1, data=b"x"))
    db.commit()
    resp = client.post(f"{o}/asset-items/merge-split", headers=env["h"], json={"groups": {
        groups["Противень перфорированный"]["key"]: {"clear_price": True},
        groups["Шпилька под противни"]["key"]: {"price": "4500"},
        groups["Лист для печи"]["key"]: {},
        groups["Уголок труба"]["key"]: {"clear_price": True}}})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"groups": 4, "removed": 4 + 1 + 19 + 5, "errors": []}
    db.expire_all()
    tray_card = db.query(AssetItem).filter_by(name="Противень перфорированный").one()
    assert (tray_card.quantity, tray_card.purchase_price) == (5, None)
    assert not tray_card.import_key.split("#")[1].count(".")  # ключ строки файла, а не штуки
    pin = db.query(AssetItem).filter_by(name="Шпилька под противни").one()
    assert (pin.quantity, pin.purchase_price, pin.id) == (2, 4500, items[0].id)
    assert db.query(AssetItemFile).filter_by(item_id=pin.id).count() == 1
    events = [e.action for e in db.query(AssetEvent).filter_by(item_id=pin.id)]
    assert events.count("imported") == 2 and "merged" in events
    assert db.query(AssetItem).filter_by(name="Лист для печи").one().quantity == 20

    # повторная загрузка того же файла узнаёт собранные строки
    _, again = load(client, env, raw)
    assert again["created"] == 0

    # объединить отмеченные
    vitrines = db.query(AssetItem).filter_by(name="Витрина").order_by(AssetItem.number).all()
    angle = db.query(AssetItem).filter_by(name="Уголок труба").one()
    resp = client.post(f"{o}/asset-items/merge", headers=env["h"], json={
        "ids": [v.id for v in vitrines[:2]], "keep_id": vitrines[1].id, "name": "Витрина холодильная"})
    assert resp.status_code == 200, resp.text
    assert (resp.json()["quantity"], resp.json()["name"], resp.json()["number"]) == (2, "Витрина холодильная",
                                                                                      vitrines[1].number)
    assert client.post(f"{o}/asset-items/merge", headers=mol,
                       json={"ids": [vitrines[1].id, vitrines[2].id]}).status_code == 403

    # места из примечаний → ЦФО и склад
    bakery = env["post"]("cfos", {"name": "Пекарская 5"})
    resp = client.get(f"{o}/asset-items/places", headers=env["h"])
    assert resp.status_code == 200, resp.text
    places = {x["text"]: x for x in resp.json()}
    assert places["Пекарская 5"]["cfo_id"] == bakery["id"] and places["Луна"]["cfo_id"] is None
    resp = client.post(f"{o}/asset-items/places", headers=env["h"], json={"places": {
        places["Пекарская 5"]["key"]: {"cfo_id": bakery["id"]},
        places["Луна"]["key"]: {"cfo_id": env["shop"]["id"]},
        places["склад Север"]["key"]: {}}})
    assert resp.status_code == 200, resp.text
    db.expire_all()
    pin = db.get(AssetItem, pin.id)
    assert (pin.cfo_id, pin.status) == (bakery["id"], "in_use") and "Место в файле" not in pin.note
    last = db.query(AssetEvent).filter_by(item_id=pin.id).order_by(AssetEvent.id.desc()).first()
    assert "место из файла «Пекарская 5»" in last.details and "Пекарская 5" in last.details
    left = {x["text"] for x in client.get(f"{o}/asset-items/places", headers=env["h"]).json()}
    assert "Луна" not in left and "склад Север" in left

    # разные места — нельзя
    resp = client.post(f"{o}/asset-items/merge/check", headers=env["h"], json={"ids": [vitrines[2].id, angle.id]})
    assert resp.status_code == 200 and "Разное: место (Магазин, —)" in resp.json()["problems"]
    assert client.post(f"{o}/asset-items/merge", headers=env["h"],
                       json={"ids": [vitrines[2].id, angle.id]}).status_code == 422
