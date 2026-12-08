"""Отметка залога по списку номеров (docs/TZ.md, раздел 40, «Детали 34.2»). Данные вымышленные."""

from tests.test_assets import member
from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401

NOTICE = ("Номер имущества: БП-000101\nНомер имущества: BA-000102_1\nНомер имущества: БП-000999\n"
          "Иванов Иван Иванович, 01.01.1970\nАКЦИОНЕРНОЕ ОБЩЕСТВО \"БАНК\"\n2\t06.05.2026\t2026-012-000000-016\n"
          "История изменений\tНомер имущества: БП-000101\n").encode("cp1251")


def test_match_by_list(client, env, db, make_user, headers_for):  # noqa: F811
    _, aho = member(db, make_user, headers_for, env, "aho", "aho_operator")
    _, mol = member(db, make_user, headers_for, env, "mol", "mol")
    o = env["o"]
    bank = env["post"]("counterparties", {"name": "Банк Залоговый", "kind": "legal", "inn": "7700000001"})
    other_bank = env["post"]("counterparties", {"name": "Банк Второй", "kind": "legal", "inn": "7700000002"})

    def item(name, number):
        return client.post(f"{o}/asset-items", headers=aho, json={"name": name, "accounting_number": number}).json()[0]

    a, b, c = item("Печь", "БП-000101"), item("Стол", "ВА-000102_1"), item("Шкаф", "БП-000103")
    pledge = client.post(f"{o}/asset-pledges", headers=aho, json={"counterparty_id": bank["id"]}).json()
    other = client.post(f"{o}/asset-pledges", headers=aho, json={"counterparty_id": other_bank["id"]}).json()
    client.post(f"{o}/asset-items/bulk", headers=aho, json={"ids": [b["id"]], "pledge_id": other["id"]})
    client.post(f"{o}/asset-items/bulk", headers=aho, json={"ids": [c["id"]], "pledge_id": pledge["id"]})

    url = f"/api/asset-pledges/{pledge['id']}/match"
    hdr = {"Content-Type": "application/octet-stream"}
    assert client.post(url, headers={**mol, **hdr}, content=NOTICE).status_code == 403
    assert client.post(url, headers={**aho, **hdr}, content=b"nothing here").status_code == 422
    r = client.post(url, headers={**aho, **hdr}, content=NOTICE).json()  # dry_run по умолчанию
    assert (r["numbers"], r["marked"], r["missing"], r["in_pledge_not_in_file"]) == (3, 2, ["БП-000999"], 1)
    assert {i["number"]: i["status"] for i in r["items"]} == {a["number"]: "will", b["number"]: "other"}
    assert client.get(f"/api/asset-items/{a['id']}", headers=aho).json()["pledge_id"] is None

    r = client.post(url + "?dry_run=false", headers={**aho, **hdr}, content=NOTICE).json()
    assert r["marked"] == 2
    for x in (a, b, c):
        assert client.get(f"/api/asset-items/{x['id']}", headers=aho).json()["pledge_id"] == pledge["id"]
    events = client.get(f"/api/asset-items/{b['id']}/events", headers=aho).json()
    assert "по списку номеров" in events[-1]["details"]
    r = client.post(url, headers={**aho, **hdr}, content=NOTICE).json()
    assert r["marked"] == 0 and {i["status"] for i in r["items"]} == {"already"}
