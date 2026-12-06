"""Объединение карточек имущества и разнесение мест из файла по ЦФО (docs/TZ.md, раздел 38, «Детали 30.3»).
Право — правка имущества (ASSETS_EDIT); видны и меняются только карточки, которые пользователь видит."""

from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select

from app.api.access import get_organization_for
from app.api.assets import ItemOut, Scope, _out
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import AssetItem
from app.services import asset_merge as service
from app.services import assets

router = APIRouter(prefix="/api", tags=["Имущество"])

Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]


def _scope(db, user, organization_id: int) -> Scope:
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    return Scope(db, user, organization_id)


def _422(exc) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


def _items(db, organization_id: int, scope: Scope, ids: list[int]) -> list[AssetItem]:
    ids = list(dict.fromkeys(ids))
    items = list(db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id,
                                                    AssetItem.id.in_(ids))))
    if len(items) != len(ids) or not all(scope.visible(i) for i in items):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Часть карточек не найдена")
    return items


# --- объединение отмеченных ---


class MergeIn(BaseModel):
    ids: Annotated[list[int], Field(min_length=2, max_length=service.MAX_ITEMS)]
    keep_id: int | None = None  # какая карточка остаётся (по умолчанию — с меньшим номером)
    name: Annotated[str, StringConstraints(strip_whitespace=True, max_length=255)] = ""
    purchase_price: Price | None = None  # цена штуки; не передана — одинаковая или средняя по штукам
    clear_price: bool = False


class CheckOut(BaseModel):
    problems: list[str]
    quantity: int
    prices: list[Decimal]
    names: list[str]


@router.post("/organizations/{organization_id}/asset-items/merge/check", response_model=CheckOut)
def check_merge(organization_id: int, body: MergeIn, user: CurrentUser, db: DbSession):
    """Можно ли объединить отмеченные (ничего не записывает)."""
    scope = _scope(db, user, organization_id)
    items = _items(db, organization_id, scope, body.ids)
    found = service.problems(items, service.Busy(db, organization_id), assets.Labels.load(db, organization_id))
    return CheckOut(problems=found, quantity=sum(i.quantity for i in items),
                    prices=sorted({i.purchase_price for i in items if i.purchase_price is not None}),
                    names=list(dict.fromkeys(i.name for i in sorted(items, key=lambda i: i.number))))


@router.post("/organizations/{organization_id}/asset-items/merge", response_model=ItemOut)
def merge_items(organization_id: int, body: MergeIn, user: CurrentUser, db: DbSession):
    scope = _scope(db, user, organization_id)
    items = _items(db, organization_id, scope, body.ids)
    try:
        keep = service.merge(db, user, items, keep_id=body.keep_id, name=body.name or None,
                             price=body.purchase_price, clear_price=body.clear_price)
    except (service.MergeError, assets.AssetError) as exc:
        db.rollback()
        raise _422(exc) from None
    db.commit()
    db.refresh(keep)
    return _out(db, [keep], scope)[0]


# --- разбитые строки общего списка ---


class GroupOut(BaseModel):
    key: str
    name: str
    cards: int
    quantity: int
    first_number: str
    last_number: str
    cfo_name: str
    warehouse_name: str
    employee_name: str
    price: Decimal | None
    prices: int  # сколько разных цен
    price_flag: bool  # цена похожа на сумму договора
    problems: list[str]


@router.get("/organizations/{organization_id}/asset-items/split-groups", response_model=list[GroupOut])
def split_groups(organization_id: int, user: CurrentUser, db: DbSession):
    scope = _scope(db, user, organization_id)
    labels = assets.Labels.load(db, organization_id)
    out = []
    for g in service.split_groups(db, organization_id, scope.visible):
        first = g.items[0]
        prices = {i.purchase_price for i in g.items}
        out.append(GroupOut(
            key=g.key, name=first.name, cards=len(g.items), quantity=sum(i.quantity for i in g.items),
            first_number=first.number, last_number=g.items[-1].number, cfo_name=labels.cfos.get(first.cfo_id, ""),
            warehouse_name=labels.warehouses.get(first.warehouse_id, ""),
            employee_name=labels.employees.get(first.employee_id, ""),
            price=first.purchase_price if len(prices) == 1 else None, prices=len(prices), price_flag=g.price_flag,
            problems=g.problems))
    return out


class GroupChoice(BaseModel):
    clear_price: bool = False
    price: Price | None = None


class MergeSplitIn(BaseModel):
    groups: Annotated[dict[str, GroupChoice], Field(min_length=1, max_length=service.MAX_ITEMS)]


class MergeSplitOut(BaseModel):
    groups: int
    removed: int
    errors: list[str]


@router.post("/organizations/{organization_id}/asset-items/merge-split", response_model=MergeSplitOut)
def merge_split(organization_id: int, body: MergeSplitIn, user: CurrentUser, db: DbSession):
    scope = _scope(db, user, organization_id)
    result = service.merge_split(db, user, organization_id, scope.visible,
                                 {k: v.model_dump() for k, v in body.groups.items()})
    db.commit()
    return MergeSplitOut(**result.__dict__)


# --- места из файла ---


class PlaceOut(BaseModel):
    key: str
    text: str
    cards: int
    quantity: int
    cfo_id: int | None
    warehouse_id: int | None
    exact: bool


@router.get("/organizations/{organization_id}/asset-items/places", response_model=list[PlaceOut])
def list_places(organization_id: int, user: CurrentUser, db: DbSession):
    scope = _scope(db, user, organization_id)
    return [PlaceOut(key=p.key, text=p.text, cards=len(p.items), quantity=sum(i.quantity for i in p.items),
                     cfo_id=p.cfo_id, warehouse_id=p.warehouse_id, exact=p.exact)
            for p in service.places(db, organization_id, scope.visible)]


class PlaceChoice(BaseModel):
    cfo_id: int | None = None
    warehouse_id: int | None = None


class PlacesIn(BaseModel):
    places: Annotated[dict[str, PlaceChoice], Field(min_length=1, max_length=2000)]


class PlacesOut(BaseModel):
    items: int
    skipped: int


@router.post("/organizations/{organization_id}/asset-items/places", response_model=PlacesOut)
def set_places(organization_id: int, body: PlacesIn, user: CurrentUser, db: DbSession):
    scope = _scope(db, user, organization_id)
    try:
        result = service.set_places(db, user, organization_id, scope.visible,
                                    {k: v.model_dump() for k, v in body.places.items()})
    except service.MergeError as exc:
        db.rollback()
        raise _422(exc) from None
    db.commit()
    return PlacesOut(**result.__dict__)
