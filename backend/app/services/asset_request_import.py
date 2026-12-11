"""Заявки на имущество из Excel (docs/TZ.md, раздел 40, «Детали 34.1»).

Одна строка — одна заявка; заявки создаются черновиками («1 а»). Повторная загрузка создаёт новые заявки («2 б»).
Если хотя бы в одной строке ошибка — не загружается ничего, в итогах все строки с ошибками («3 б»).
Здесь — шаблон и разбор файла в поля заявки; создание (с проверками прав по ветке ЦФО и ЦФУ) — в API.
"""

import datetime as dt
import re

from openpyxl import Workbook
from openpyxl.styles import Font
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.datavalidation import DataValidation
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import AssetCategory, InvestmentProject, LegalEntity
from app.services import plan as plan_service
from app.services.asset_route import EXPENSE_SECTIONS
from app.services.excel_import import (
    ArticleLookup,
    Column,
    RowError,
    RowProblem,
    TreeLookup,
    _decimal,
    _digits,
    _help_sheet,
    _read_rows,
    _sheet_with_header,
    _text,
    _to_bytes,
    cfo_lookup,
    executor_lookup,
)
from app.services.assets import MAX_COUNT
from app.services.investment_projects import project_name

COLUMNS = [
    Column("Наименование", "name", True, 36, hint="Что нужно (обязательно)"),
    Column("Количество", "quantity", False, 11, hint=f"Целое число от 1 до {MAX_COUNT}; пусто — 1"),
    Column("Категория", "category", False, 22, hint="Категория имущества из справочника"),
    Column("ЦФО", "cfo", False, 34, True,
           "Код, «код название», путь «Компания / … / Магазин» или название; пусто — вся компания"),
    Column("Юрлицо", "entity", False, 22, True, "ИНН или краткое название; можно не указывать"),
    Column("Когда нужно", "needed_on", False, 12, hint="ДД.ММ.ГГГГ — по бюджету этого месяца проверяется заявка"),
    Column("Ориентир цены за штуку", "estimated_price", False, 14, hint="Число, рубли"),
    Column("Кто закупает (ЦФУ)", "executor", False, 26, True, "Код, «код название», «Отдел / Исполнитель» или название"),
    Column("Вид затрат", "cost_kind", False, 14, hint="«инвестиции» или «расход»; пусто — указать потом"),
    Column("Инвестпроект", "project", False, 28, hint="Для вида «инвестиции» — обязательно"),
    Column("Статья", "article", False, 34,
           hint="Для «инвестиций» — статья вложений (можно пусто), для «расхода» — статья расходов ОПиУ (обязательно)"),
    Column("Обоснование", "justification", False, 50, hint="Зачем нужно, до 2000 знаков"),
]
COST_KINDS = {"инвестиции": "invest", "инвестиционная": "invest", "инвест": "invest", "invest": "invest",
              "расход": "opex", "расходы": "opex", "операционная": "opex", "opex": "opex"}


def _tree_find(lookup: TreeLookup, text: str) -> int:
    """Код, путь, название — и ещё «код название» из выпадающего списка шаблона."""
    try:
        return lookup.find(text)
    except RowProblem:
        head, _, rest = text.strip().partition(" ")
        if rest and head.lower() in lookup.by_code:
            return lookup.by_code[head.lower()]
        raise


def _date(value, title: str) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    text = _text(value)
    for fmt in ("%d.%m.%Y", "%d.%m.%y", "%Y-%m-%d", "%m.%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    raise RowProblem(f"«{title}»: «{text}» — укажите дату в виде ДД.ММ.ГГГГ")


def _quantity(value) -> int:
    if value is None or _text(value) == "":
        return 1
    text = _text(value).replace(" ", "").replace(",", ".")
    try:
        number = float(text) if not isinstance(value, (int, float)) else float(value)
    except ValueError:
        raise RowProblem(f"«Количество»: «{_text(value)}» — не число") from None
    if not number.is_integer() or not 1 <= number <= MAX_COUNT:
        raise RowProblem(f"«Количество»: целое число от 1 до {MAX_COUNT}")
    return int(number)


class _Refs:
    def __init__(self, db: Session, organization_id: int):
        org = organization_id
        self.categories = {c.name.strip().lower(): c.id for c in db.scalars(
            select(AssetCategory).where(AssetCategory.organization_id == org, AssetCategory.is_active))}
        self.entities = list(db.scalars(select(LegalEntity).where(LegalEntity.organization_id == org,
                                                                  LegalEntity.is_active)))
        self.projects = list(db.scalars(select(InvestmentProject).where(
            InvestmentProject.organization_id == org, InvestmentProject.is_active, InvestmentProject.status != "done")))
        self.cfos = cfo_lookup(db, org)
        self.executors = executor_lookup(db, org)
        self.invest = [a for a, _ in plan_service.plan_articles(db, org, "inv")]
        self.opex = [a for a, _ in plan_service.plan_articles(db, org, "pl") if a.pl_section in EXPENSE_SECTIONS]
        self.invest_lookup, self.opex_lookup = ArticleLookup(self.invest), ArticleLookup(self.opex)

    def entity(self, value) -> int:
        digits, text = _digits(value), _text(value).lower()
        found = [e for e in self.entities if digits and e.inn == digits] or \
            [e for e in self.entities if text in (e.short_name.strip().lower(), (e.full_name or "").strip().lower())]
        if len(found) != 1:
            raise RowProblem(f"Юрлицо «{_text(value)}» " + ("не найдено" if not found else "— несколько, укажите ИНН"))
        return found[0].id

    def project(self, value) -> int:
        text = _text(value).lower()
        found = [p for p in self.projects if project_name(self.projects, p).strip().lower() == text]
        if not found:
            found = [p for p in self.projects if p.name.strip().lower() == text]
        if len(found) != 1:
            raise RowProblem(f"Инвестпроект «{_text(value)}» " + (
                "не найден среди действующих" if not found else "— несколько с таким названием"))
        return found[0].id

    def row(self, row: dict) -> dict:
        name = _text(row.get("name"))
        if not name:
            raise RowProblem("Не указано наименование")
        if len(name) > 255:
            raise RowProblem("Наименование — не длиннее 255 знаков")
        justification = _text(row.get("justification"))
        if len(justification) > 2000:
            raise RowProblem("Обоснование — не длиннее 2000 знаков")
        data = {"name": name, "quantity": _quantity(row.get("quantity")), "justification": justification,
                "category_id": None, "cfo_id": None, "legal_entity_id": None, "needed_on": None,
                "estimated_price": _decimal(row.get("estimated_price"), "Ориентир цены за штуку", 2),
                "executor_id": None, "cost_kind": None, "project_id": None, "budget_article_id": None}
        if _text(row.get("category")):
            data["category_id"] = self.categories.get(_text(row.get("category")).lower())
            if data["category_id"] is None:
                raise RowProblem(f"Категории «{_text(row.get('category'))}» нет в справочнике категорий имущества")
        if _text(row.get("cfo")):
            data["cfo_id"] = _tree_find(self.cfos, _text(row.get("cfo")))
        if _text(row.get("entity")):
            data["legal_entity_id"] = self.entity(row.get("entity"))
        if _text(row.get("needed_on")):
            data["needed_on"] = _date(row.get("needed_on"), "Когда нужно")
        if _text(row.get("executor")):
            data["executor_id"] = _tree_find(self.executors, _text(row.get("executor")))
        kind_text = _text(row.get("cost_kind")).lower()
        article_text, project_text = _text(row.get("article")), _text(row.get("project"))
        if kind_text:
            kind = COST_KINDS.get(kind_text)
            if kind is None:
                raise RowProblem(f"«Вид затрат»: «{_text(row.get('cost_kind'))}» — укажите «инвестиции» или «расход»")
            data["cost_kind"] = kind
            if kind == "invest":
                if not project_text:
                    raise RowProblem("Для вида «инвестиции» укажите инвестпроект")
                data["project_id"] = self.project(row.get("project"))
                if article_text:
                    data["budget_article_id"] = self.invest_lookup.find(article_text, "Статья (вложений)").id
            else:
                if project_text:
                    raise RowProblem("Инвестпроект указывается только для вида «инвестиции»")
                if not article_text:
                    raise RowProblem("Для вида «расход» укажите статью расходов ОПиУ")
                data["budget_article_id"] = self.opex_lookup.find(article_text, "Статья (расходов)").id
        elif project_text or article_text:
            raise RowProblem("Инвестпроект и статья указываются вместе с «Видом затрат»")
        return data


def parse(db: Session, organization_id: int, raw: bytes) -> tuple[list[tuple[int, dict]], list[RowError]]:
    """Строки файла → поля заявок; ошибки — по номерам строк (ExcelError — файл не читается)."""
    refs = _Refs(db, organization_id)
    rows, errors = [], []
    for number, row in _read_rows(raw, COLUMNS):
        try:
            rows.append((number, refs.row(row)))
        except RowProblem as exc:
            errors.append(RowError(number, str(exc)))
    return rows, errors


def _cfo_label(cfo, names: dict[int, str]) -> str:
    return f"{cfo.code} {cfo.name}" if cfo.code else " / ".join(names[int(i)] for i in str(cfo.path).split("."))


def template(db: Session, organization_id: int) -> bytes:
    from app.models import Cfo, Executor

    refs = _Refs(db, organization_id)
    wb = Workbook()
    ws = wb.active
    ws.title = "Заявки"
    _sheet_with_header(ws, COLUMNS)
    cfos = list(db.scalars(select(Cfo).where(Cfo.organization_id == organization_id)))
    names = {c.id: c.name for c in cfos}
    active_cfos = sorted((c for c in cfos if c.is_active),
                         key=lambda c: (0, [int(x) for x in re.findall(r"\d+", c.code)], "") if c.code
                         else (1, [], _cfo_label(c, names)))
    executors = list(db.scalars(select(Executor).where(Executor.organization_id == organization_id, Executor.is_active)))
    ex_names = {e.id: e.name for e in executors}
    lists = {
        "category": sorted(c.name for c in db.scalars(select(AssetCategory).where(
            AssetCategory.organization_id == organization_id, AssetCategory.is_active))),
        "cfo": [_cfo_label(c, names) for c in active_cfos],
        "entity": sorted(e.short_name for e in refs.entities),
        "executor": sorted(f"{e.code} {e.name}" if e.code else
                           (f"{ex_names.get(e.parent_id, '')} / {e.name}" if e.parent_id else e.name) for e in executors),
        "cost_kind": ["инвестиции", "расход"],
        "project": sorted(project_name(refs.projects, p) for p in refs.projects),
        "article": [a.display_name for a in refs.invest] + [a.display_name for a in refs.opex],
    }
    titles = {"category": "Категории", "cfo": "ЦФО", "entity": "Юрлица", "executor": "ЦФУ (кто закупает)",
              "cost_kind": "Вид затрат", "project": "Инвестпроекты", "article": "Статьи (вложений, затем расходов)"}
    ref_ws = wb.create_sheet("Справочники")
    position = {c.key: i for i, c in enumerate(COLUMNS, start=1)}
    for col, (key, values) in enumerate(lists.items(), start=1):
        letter = get_column_letter(col)
        ref_ws.cell(row=1, column=col, value=titles[key]).font = Font(bold=True)
        ref_ws.column_dimensions[letter].width = 40
        for r, value in enumerate(values, start=2):
            ref_ws.cell(row=r, column=col, value=value).number_format = "@"
        if values:
            dv = DataValidation(type="list", formula1=f"=Справочники!${letter}$2:${letter}${len(values) + 1}",
                                allow_blank=True, showErrorMessage=False)
            ws.add_data_validation(dv)
            target = get_column_letter(position[key])
            dv.add(f"{target}2:{target}1000")
    for r in range(2, 1001):
        ws.cell(row=r, column=position["needed_on"]).number_format = "DD.MM.YYYY"
        ws.cell(row=r, column=position["estimated_price"]).number_format = "#,##0.00"
    _help_sheet(wb, COLUMNS, [
        "Загрузка заявок на имущество: одна строка — одна заявка. Заявки создаются черновиками — проверьте и подайте.",
        "Первая строка листа «Заявки» — заголовки, не меняйте их. Обязательна только колонка «Наименование».",
        "Подсказки для колонок — на листе «Справочники» (в ячейках — выпадающие списки, можно писать и вручную).",
        "Если хотя бы в одной строке ошибка, не загружается ничего: исправьте строки из итогов и загрузите файл снова.",
        "Повторная загрузка того же файла создаёт новые заявки — не загружайте один файл дважды.",
        "Чтобы подать заявку на согласование, нужны ЦФО, «Когда нужно», ориентир цены и вид затрат — их можно "
        "заполнить сразу здесь.",
    ])
    return _to_bytes(wb)
