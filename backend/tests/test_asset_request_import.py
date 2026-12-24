"""Заявки на имущество из Excel (docs/TZ.md, раздел 40, «Детали 34.1»). Данные вымышленные."""

import io

from openpyxl import Workbook, load_workbook

from tests.test_closing import env as closing_env  # noqa: F401
from tests.test_payment_requests import env  # noqa: F401

HEAD = ["Наименование", "Количество", "Категория", "ЦФО", "Юрлицо", "Когда нужно", "Ориентир цены за штуку",
        "Кто закупает (ЦФУ)", "Вид затрат", "Инвестпроект", "Статья", "Обоснование"]


def xlsx(rows):
    wb = Workbook()
    ws = wb.active
    ws.append(HEAD)
    for r in rows:
        ws.append(r)
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def upload(client, env, rows, h=None):
    return client.post(f"{env['o']}/asset-requests/import", headers={**(h or env["h"]),
                       "Content-Type": "application/octet-stream"}, content=xlsx(rows))


def requests(client, env):
    return client.get(f"{env['o']}/asset-requests", headers=env["h"]).json()


def test_template(client, env):  # noqa: F811
    assert client.get(f"{env['o']}/asset-requests/template.xlsx", headers=env["ceo"]).status_code == 403
    resp = client.get(f"{env['o']}/asset-requests/template.xlsx", headers=env["h"])
    assert resp.status_code == 200
    wb = load_workbook(io.BytesIO(resp.content))
    assert wb.sheetnames == ["Заявки", "Справочники", "Как заполнять"]
    assert [c.value for c in wb["Заявки"][1]][:4] == ["Наименование*", "Количество", "Категория", "ЦФО"]
    refs = wb["Справочники"]
    cfos = [refs.cell(row=r, column=2).value for r in range(2, refs.max_row + 1)]
    assert "Магазин" in cfos and "Офис" in cfos
    assert wb["Заявки"].data_validations.dataValidation  # выпадающие списки


def test_import_all_or_nothing(client, env):  # noqa: F811
    good = [
        ["Холодильник", 2, None, "Магазин", None, "15.03.2027", 40000, None, "расход", None,
         "Прочие управленческие расходы", "сломался старый"],
        ["Стеллаж", None, None, "Офис", env["le"].inn, None, "1500,50", None, None, None, None, None],
    ]
    bad = good + [
        ["Ноутбук", 1, None, "Офис", None, None, None, None, "инвестиции", None, None, None],  # нет проекта
        ["Принтер", "два", None, "Офис", None, None, None, None, None, None, None, None],
        ["Шкаф", 1, None, None, None, None, None, None, None, None, None, None],  # два верхних ЦФО — укажите
    ]
    resp = upload(client, env, bad)
    assert resp.status_code == 200, resp.text
    out = resp.json()
    assert (out["rows"], out["created"]) == (5, [])
    assert [(e["row"], e["error"]) for e in out["errors"]] == [
        (4, "Для вида «инвестиции» укажите инвестпроект"),
        (5, "«Количество»: «два» — не число"),
        (6, "Укажите ЦФО"),
    ]
    assert requests(client, env) == []  # при ошибке не загружено ничего

    out = upload(client, env, good).json()
    assert (out["rows"], out["created"], out["errors"]) == (2, [1, 2], [])
    by_name = {r["name"]: r for r in requests(client, env)}
    fridge, shelf = by_name["Холодильник"], by_name["Стеллаж"]
    assert (fridge["status"], fridge["quantity"], fridge["cfo_name"], fridge["needed_on"], fridge["cost_kind"]) == \
        ("draft", 2, "Магазин", "2027-03-15", "opex")
    assert fridge["budget_article_id"] == env["art"]["Прочие управленческие расходы"]
    assert (shelf["quantity"], shelf["estimated_price"], shelf["legal_entity_id"]) == (1, "1500.50", env["le"].id)
    # повторная загрузка создаёт новые заявки («2 б»)
    assert upload(client, env, good).json()["created"] == [3, 4]


def test_import_branch(client, env):  # noqa: F811
    """Руководитель ЦФО (офис) — только своя ветка; без права подавать заявки — 403."""
    out = upload(client, env, [["Стол", 1, None, "Магазин", None, None, None, None, None, None, None, None]],
                 h=env["head"]).json()
    assert out["errors"] == [{"row": 2, "error": "Укажите ЦФО своей ветки"}]
    out = upload(client, env, [["Стол", 1, None, "Офис", None, None, None, None, None, None, None, None]],
                 h=env["head"]).json()
    assert out["created"] == [1]
    assert upload(client, env, [["Стол"]], h=env["ceo"]).status_code == 403


# Проверки совместимости с историческим маршрутом заявок.
import pytest as _pytest_legacy
pytestmark = _pytest_legacy.mark.usefixtures("legacy_asset_workflow")
