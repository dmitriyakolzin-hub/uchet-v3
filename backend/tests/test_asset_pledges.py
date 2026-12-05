"""Имущество, шаг 30.1: количество в карточке, другие номера, год выпуска, поставщик, залоги
(docs/TZ.md, раздел 38, «Детали 30.1»). Данные вымышленные."""

import io

from openpyxl import Workbook, load_workbook

from tests.test_assets import items, member
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401


def test_item_numbers_and_pledges(client, env, db, make_user, headers_for):  # noqa: F811
    _, aho = member(db, make_user, headers_for, env, "aho", "aho_operator")
    _, mol = member(db, make_user, headers_for, env, "mol", "mol")
    bank = env["post"]("counterparties", {"name": "Банк Залоговый", "kind": "legal", "inn": "7700000001"})
    o = env["o"]

    resp = client.post(f"{o}/asset-items", headers=aho, json={
        "name": "Противень 600×400", "quantity": 58, "accounting_number": "БП-001412", "onec_number": "00077",
        "lessor_number": "Х_2_99_Л", "year_made": 2021, "supplier_id": env["cp"]["id"], "purchase_price": "1200",
        "cfo_id": env["shop"]["id"]})
    assert resp.status_code == 201, resp.text
    tray = resp.json()[0]
    assert (tray["quantity"], tray["accounting_number"], tray["year_made"], tray["supplier_id"]) == \
        (58, "БП-001412", 2021, env["cp"]["id"])
    assert tray["supplier_name"]
    assert client.post(f"{o}/asset-items", headers=aho, json={"name": "Х", "year_made": 1800}).status_code == 422
    assert client.post(f"{o}/asset-items", headers=aho, json={"name": "Х", "quantity": 0}).status_code == 422
    fridge = client.post(f"{o}/asset-items", headers=aho, json={"name": "Шкаф холодильный",
                                                                "purchase_price": "121700"}).json()[0]
    # поиск — по всем номерам
    for text in ("бп-0014", "00077", "х_2_99"):
        assert [i["id"] for i in items(client, env, search=text)] == [tray["id"]]

    # залог: заводит право правки имущества, МОЛ — нет
    pledge_body = {"counterparty_id": bank["id"], "legal_entity_id": env["le"].id, "number": "12-З",
                   "pledge_date": "2025-04-23", "amount": "14000000"}
    assert client.post(f"{o}/asset-pledges", headers=mol, json=pledge_body).status_code == 403
    assert client.post(f"{o}/asset-pledges", headers=env["other"], json=pledge_body).status_code == 404
    resp = client.post(f"{o}/asset-pledges", headers=aho, json=pledge_body)
    assert resp.status_code == 201, resp.text
    pledge = resp.json()
    assert (pledge["status"], pledge["items"]) == ("active", 0)
    assert client.post(f"{o}/asset-pledges", headers=aho, json={**pledge_body, "status": "closed"}).status_code == 422

    # в залог — групповым изменением; история «залог: — → Банк …»
    resp = client.post(f"{o}/asset-items/bulk", headers=aho, json={"ids": [tray["id"], fridge["id"]],
                                                                   "pledge_id": pledge["id"]})
    assert resp.status_code == 200, resp.text
    assert all(i["pledge_name"].startswith("Банк Залоговый, № 12-З") for i in resp.json())
    events = client.get(f"/api/asset-items/{fridge['id']}/events", headers=aho).json()
    assert "залог: — → Банк Залоговый" in events[-1]["details"]
    listed = client.get(f"{o}/asset-pledges", headers=mol).json()  # смотреть — право на имущество
    assert (listed[0]["items"], listed[0]["quantity"], listed[0]["value"]) == (2, 59, "191300.00")
    assert len(items(client, env, pledge_id=pledge["id"])) == 2
    assert client.delete(f"/api/asset-pledges/{pledge['id']}", headers=aho).status_code == 422

    # выгрузка реестра по залогу — с новыми колонками; шаблон загружается обратно
    resp = client.get(f"{o}/asset-items.xlsx", headers=aho, params={"pledge_id": pledge["id"]})
    ws = load_workbook(io.BytesIO(resp.content)).active
    head = [c.value for c in ws[1]]
    row = dict(zip(head, [c.value for c in ws[2]]))
    assert ws.cell(row=4, column=1).value is None and ws.cell(row=3, column=1).value
    assert {row["Инв. № бухгалтерии"], ws.cell(row=3, column=head.index("Инв. № бухгалтерии") + 1).value} == \
        {"БП-001412", None}
    wb = Workbook()
    sheet = wb.active
    sheet.append(["Наименование", "Инв. № бухгалтерии", "Год выпуска", "Штук в карточке", "Поставщик"])
    sheet.append(["Стеллаж", "БП-000555", 2023, 6, env["cp"]["name"]])
    buf = io.BytesIO()
    wb.save(buf)
    resp = client.post(f"{o}/import/asset-items", headers=aho, content=buf.getvalue())
    assert resp.status_code == 200 and resp.json()["created"] == 1, resp.text
    shelf = items(client, env, search="БП-000555")[0]
    assert (shelf["quantity"], shelf["year_made"], shelf["supplier_id"]) == (6, 2023, env["cp"]["id"])

    # снять с залога, отметить залог снятым, удалить
    client.post(f"{o}/asset-items/bulk", headers=aho, json={"ids": [tray["id"], fridge["id"]], "pledge_id": None})
    resp = client.put(f"/api/asset-pledges/{pledge['id']}", headers=aho,
                      json={**pledge_body, "status": "closed", "closed_on": "2026-01-10"})
    assert resp.status_code == 200 and resp.json()["status_title"] == "Снят"
    assert client.delete(f"/api/asset-pledges/{pledge['id']}", headers=aho).status_code == 204
