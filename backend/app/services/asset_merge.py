"""Объединение карточек имущества и разнесение мест по ЦФО (docs/TZ.md, раздел 38, «Детали 30.3»).

Карточки, разбитые загрузкой общего списка по штукам, собираются обратно в одну карточку с количеством; любые
отмеченные карточки с одинаковым юрлицом, местом, МОЛ, договором лизинга, залогом, статусом и учётом — тоже.
История, файлы, работы, строки перемещений, выбытий и инвентаризаций переходят в оставшуюся карточку."""

import re
from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app.core.money import round_money
from app.models import (
    AssetEvent,
    AssetItem,
    AssetItemFile,
    Cfo,
    User,
    Warehouse,
)
from app.models.asset import AssetDisposalItem, AssetInventoryLine, AssetTransferItem, AssetWork
from app.services import asset_disposal, asset_operation, assets
from app.services.asset_list_import import CONTRACT_SUM_MIN, SUM_TOLERANCE, letters, suggest_place

# что должно совпадать у объединяемых карточек
SAME = {"legal_entity_id": "юрлицо", "cfo_id": "место", "warehouse_id": "склад", "employee_id": "МОЛ",
        "status": "статус", "ownership": "владение", "lease_contract_id": "договор лизинга", "pledge_id": "залог",
        "accounting": "учёт"}
SPLIT_KEY = re.compile(r"^(list:.+)\.(\d+)$")  # «list:<подпись>#1.17» — 17-я штука строки «list:<подпись>#1»
PLACE_NOTE = "Место в файле: "
MAX_ITEMS = 5000


class MergeError(ValueError):
    pass


def _base_key(item: AssetItem) -> str | None:
    match = SPLIT_KEY.match(item.import_key or "")
    return match.group(1) if match else None


class Busy:
    """Единицы в неподтверждённых перемещениях и выбытиях организации."""

    def __init__(self, db: Session, organization_id: int):
        self.moving = asset_operation.pending_item_ids(db, organization_id)
        self.leaving = asset_disposal.pending_item_ids(db, organization_id)


def problems(items: list[AssetItem], busy: Busy, labels: assets.Labels) -> list[str]:
    """Почему карточки нельзя объединить (пусто — можно)."""
    if len(items) < 2:
        return ["Отметьте хотя бы две карточки"]
    out = []
    for item in items:
        if item.status == "disposed":
            out.append(f"{item.number} выбыла")
        elif item.fixed_asset_id is not None or item.accounting == "fixed_asset":
            out.append(f"{item.number} стоит на учёте как основное средство")
        elif item.id in busy.moving:
            out.append(f"{item.number} в перемещении")
        elif item.id in busy.leaving:
            out.append(f"{item.number} в выбытии")
    for key, title in SAME.items():
        values = sorted({getattr(i, key) for i in items}, key=lambda v: (v is None, str(v)))
        if len(values) > 1:
            shown = ", ".join(labels.value(key, v) for v in values[:4]) + (" …" if len(values) > 4 else "")
            out.append(f"Разное: {title} ({shown})")
    return out


def _weighted(items: list[AssetItem], attr: str) -> Decimal | None:
    known = [(getattr(i, attr), i.quantity) for i in items if getattr(i, attr) is not None]
    if not known:
        return None
    if len({v for v, _ in known}) == 1:
        return known[0][0]
    return round_money(sum(v * q for v, q in known) / sum(q for _, q in known))


def _move_unique(db: Session, model, parent: str, keep_id: int, other_ids: list[int]) -> None:
    """Строки документов (перемещения, выбытия, инвентаризации) — на оставшуюся карточку; если в документе она уже
    есть, строка объединённой карточки удаляется."""
    parent_col = getattr(model, parent)
    taken = set(db.scalars(select(parent_col).where(model.item_id == keep_id)))
    for row in db.scalars(select(model).where(model.item_id.in_(other_ids)).order_by(model.id)):
        value = getattr(row, parent)
        if value in taken:
            db.delete(row)
        else:
            row.item_id = keep_id
            taken.add(value)


def merge(db: Session, user: User, items: list[AssetItem], *, keep_id: int | None = None, name: str | None = None,
          price: Decimal | None = None, clear_price: bool = False, labels: assets.Labels | None = None,
          busy: Busy | None = None) -> AssetItem:
    """Объединить карточки в одну: количество складывается; цена — указанная, иначе одинаковая или средняя по штукам."""
    if not items:
        raise MergeError("Отметьте хотя бы две карточки")
    org = items[0].organization_id
    labels = labels or assets.Labels.load(db, org)
    found = problems(items, busy or Busy(db, org), labels)
    if found:
        raise MergeError("; ".join(found))
    items = sorted(items, key=lambda i: i.number)
    keep = next((i for i in items if i.id == keep_id), None) if keep_id is not None else items[0]
    if keep is None:
        raise MergeError("Оставляемая карточка — не из отмеченных")
    others = [i for i in items if i.id != keep.id]
    other_ids = [i.id for i in others]
    before = assets.snapshot(keep)

    total = sum(i.quantity for i in items)
    new_price = None if clear_price else price if price is not None else _weighted(items, "purchase_price")
    upgraded = _weighted(items, "upgraded_price")
    remaining = [i.lease_remaining for i in items if i.lease_remaining is not None]
    notes = [keep.note] if keep.note else []
    for i in others:
        if i.note and i.note not in notes:
            notes.append(f"{i.number}: {i.note}")
    numbers = []
    for i in others:
        parts = [f"{title} {value}" for value, own, title in (
            (i.serial_number, keep.serial_number, "зав. №"), (i.accounting_number, keep.accounting_number, "инв. № бух."),
            (i.onec_number, keep.onec_number, "инв. № 1С"), (i.lessor_number, keep.lessor_number, "инв. № ЛД"))
            if value and value != own]
        if parts:
            numbers.append(f"{i.number}: {', '.join(parts)}")
    if numbers:
        notes.append("Номера объединённых карточек: " + "; ".join(numbers))
    bases = {_base_key(i) for i in items}
    base = bases.pop() if len(bases) == 1 else None

    for model in (AssetEvent, AssetItemFile, AssetWork):
        db.execute(update(model).where(model.item_id.in_(other_ids)).values(item_id=keep.id))
    _move_unique(db, AssetTransferItem, "transfer_id", keep.id, other_ids)
    _move_unique(db, AssetDisposalItem, "disposal_id", keep.id, other_ids)
    _move_unique(db, AssetInventoryLine, "inventory_id", keep.id, other_ids)
    db.flush()
    taken_numbers = [i.number for i in others]
    for i in others:
        db.delete(i)
    db.flush()

    keep.quantity = total
    keep.purchase_price = new_price
    keep.upgraded_price = upgraded
    if remaining:
        keep.lease_remaining = sum(remaining)
    if name and name.strip():
        keep.name = name.strip()[:255]
    for attr in ("category_id", "supplier_id", "year_made"):
        if getattr(keep, attr) is None:
            setattr(keep, attr, next((getattr(i, attr) for i in others if getattr(i, attr) is not None), None))
    dates = [i.acquired_on for i in items if i.acquired_on is not None]
    keep.acquired_on = min(dates) if dates else None
    keep.note = "; ".join(notes)[:2000]
    if base is not None and keep.import_key != base:
        taken = db.scalar(select(AssetItem.id).where(AssetItem.organization_id == org, AssetItem.import_key == base,
                                                     AssetItem.id != keep.id))
        if taken is None:
            keep.import_key = base  # повторная загрузка того же файла узнаёт строку
    assets.validate(db, keep)
    shown = ", ".join(taken_numbers[:10]) + (f" и ещё {len(taken_numbers) - 10}" if len(taken_numbers) > 10 else "")
    details = f"объединены {shown} ({len(items)} карточек, {total} шт.)"
    changes = assets.changes_text(labels, before, {k: getattr(keep, k) for k in ("name", "quantity", "purchase_price")})
    assets.event(db, keep, user, "merged", details + (f"; {changes}" if changes else ""))
    db.flush()
    return keep


# --- разбитые строки общего списка ---


def _flagged_prices(items: list[AssetItem]) -> set[Decimal]:
    """Цены, похожие на сумму договора: одна и та же (±10 ₽, от 500 000 ₽) у трёх и больше разных наименований."""
    names: dict[Decimal, set[str]] = defaultdict(set)
    for i in items:
        if i.purchase_price is not None and i.purchase_price >= CONTRACT_SUM_MIN:
            names[i.purchase_price].add(letters(i.name))
    flagged: set[Decimal] = set()
    cluster: list[Decimal] = []
    cluster_names: set[str] = set()
    for value in sorted(names) + [None]:
        if value is not None and cluster and value - cluster[-1] <= SUM_TOLERANCE:
            cluster.append(value)
            cluster_names |= names[value]
            continue
        if len(cluster_names) >= 3:
            flagged.update(cluster)
        if value is not None:
            cluster, cluster_names = [value], set(names[value])
    return flagged


@dataclass
class SplitGroup:
    key: str
    items: list[AssetItem]
    problems: list[str]
    price_flag: bool


def split_groups(db: Session, organization_id: int, visible) -> list[SplitGroup]:
    """Карточки одной строки общего списка, заведённые по штукам."""
    all_items = list(db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id)))
    flagged = _flagged_prices(all_items)
    groups: dict[str, list[AssetItem]] = defaultdict(list)
    for item in all_items:
        base = _base_key(item)
        if base is not None and visible(item):
            groups[base].append(item)
    labels = assets.Labels.load(db, organization_id)
    busy = Busy(db, organization_id)
    out = []
    for key, items in groups.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda i: i.number)
        out.append(SplitGroup(key, items, problems(items, busy, labels),
                              any(i.purchase_price in flagged for i in items)))
    out.sort(key=lambda g: (-len(g.items), g.items[0].name.lower()))
    return out


@dataclass
class MergeResult:
    groups: int = 0
    removed: int = 0
    errors: list[str] = field(default_factory=list)


def merge_split(db: Session, user: User, organization_id: int, visible, choices: dict[str, dict]) -> MergeResult:
    """choices: ключ строки → {clear_price, price}. Каждая строка — в своей точке сохранения."""
    labels = assets.Labels.load(db, organization_id)
    busy = Busy(db, organization_id)
    groups = {g.key: g for g in split_groups(db, organization_id, visible)}
    result = MergeResult()
    for key, choice in choices.items():
        group = groups.get(key)
        if group is None:
            result.errors.append(f"Строка {key}: карточек для объединения нет")
            continue
        try:
            with db.begin_nested():
                merge(db, user, group.items, price=choice.get("price"), clear_price=bool(choice.get("clear_price")),
                      labels=labels, busy=busy)
            result.groups += 1
            result.removed += len(group.items) - 1
        except (MergeError, assets.AssetError) as exc:
            result.errors.append(f"«{group.items[0].name}» ({group.items[0].number}…): {exc}")
    return result


# --- места из файла → ЦФО и склад ---


def place_of(note: str) -> str | None:
    for part in note.split("; "):
        if part.startswith(PLACE_NOTE):
            return part[len(PLACE_NOTE):].strip() or None
    return None


def _without_place(note: str) -> str:
    return "; ".join(p for p in note.split("; ") if not p.startswith(PLACE_NOTE))


def _key(text: str) -> str:
    return " ".join(text.lower().replace("ё", "е").split())


@dataclass
class Place:
    key: str
    text: str
    items: list[AssetItem]
    cfo_id: int | None
    warehouse_id: int | None
    exact: bool


def places(db: Session, organization_id: int, visible) -> list[Place]:
    """Места из примечаний карточек («Место в файле: …»), для которых ЦФО и склад не выбраны при загрузке."""
    groups: dict[str, list[AssetItem]] = defaultdict(list)
    texts: dict[str, str] = {}
    for item in db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id,
                                                   AssetItem.note.contains(PLACE_NOTE),
                                                   AssetItem.status != "disposed")):
        text = place_of(item.note)
        if text and visible(item):
            key = _key(text)
            groups[key].append(item)
            texts.setdefault(key, text)
    cfos = list(db.scalars(select(Cfo).where(Cfo.organization_id == organization_id, Cfo.is_active)))
    warehouses = list(db.scalars(select(Warehouse).where(Warehouse.organization_id == organization_id,
                                                         Warehouse.is_active)))
    labels = assets.cfo_labels(db, organization_id)
    out = []
    for key, items in groups.items():
        cfo_id, wh_id, exact = suggest_place(texts[key], cfos, labels, warehouses)
        out.append(Place(key, texts[key], items, cfo_id, wh_id, exact))
    out.sort(key=lambda p: (-sum(i.quantity for i in p.items), p.text.lower()))
    return out


@dataclass
class PlaceResult:
    items: int = 0
    skipped: int = 0


def set_places(db: Session, user: User, organization_id: int, visible, choices: dict[str, dict]) -> PlaceResult:
    """choices: ключ места → {cfo_id, warehouse_id}. Карточки получают место, «на складе» с ЦФО — «в эксплуатации»,
    строка «Место в файле» уходит из примечания. Карточки в перемещении не меняются (место — после приёма)."""
    labels = assets.Labels.load(db, organization_id)
    busy = Busy(db, organization_id)
    by_key = {p.key: p for p in places(db, organization_id, visible)}
    result = PlaceResult()
    for key, choice in choices.items():
        cfo_id, wh_id = choice.get("cfo_id"), choice.get("warehouse_id")
        place = by_key.get(key)
        if place is None or (cfo_id is None and wh_id is None):
            continue
        for model, value, title in ((Cfo, cfo_id, "ЦФО"), (Warehouse, wh_id, "Склад")):
            if value is not None:
                record = db.get(model, value)
                if record is None or record.organization_id != organization_id:
                    raise MergeError(f"{title}: не найдено в этой организации")
        for item in place.items:
            if item.id in busy.moving or item.id in busy.leaving:
                result.skipped += 1
                continue
            before = assets.snapshot(item)
            if cfo_id is not None:
                item.cfo_id = cfo_id
                if item.status == "stock":
                    item.status = "in_use"
            if wh_id is not None:
                item.warehouse_id = wh_id
            item.note = _without_place(item.note)
            details = assets.changes_text(labels, before, {k: getattr(item, k) for k in ("cfo_id", "warehouse_id", "status")})
            assets.event(db, item, user, "edited", f"место из файла «{place.text}»: {details}")
            result.items += 1
    db.flush()
    return result

