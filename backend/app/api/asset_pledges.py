"""Залоги имущества (docs/TZ.md, раздел 38, «Детали 30.1»): залогодержатель, договор залога, сумма обязательства,
статус; имущество в залоге — поле «Залог» карточки (реестр: фильтр, «Изменить выбранные», выгрузка в Excel).

Смотреть — право ASSETS; заводить, править, удалять — ASSETS_EDIT.
"""

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Request, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.access import get_organization_for
from app.api.assets import Scope
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import AssetItem, AssetPledge, Counterparty, LegalEntity
from app.models.asset import PLEDGE_STATUSES
from app.services import asset_pledge_match as matcher
from app.services import assets as service

router = APIRouter(prefix="/api", tags=["Имущество"])

ZERO = Decimal("0.00")


class PledgeIn(BaseModel):
    counterparty_id: int
    legal_entity_id: int | None = None
    number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    pledge_date: dt.date | None = None
    amount: Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)] | None = None
    status: Literal["proposed", "active", "closed"] = "active"
    closed_on: dt.date | None = None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""


class PledgeOut(BaseModel):
    id: int
    counterparty_id: int
    counterparty_name: str
    legal_entity_id: int | None
    legal_entity_name: str
    number: str
    pledge_date: dt.date | None
    amount: Decimal | None
    status: str
    status_title: str
    closed_on: dt.date | None
    note: str
    items: int  # карточек в залоге
    quantity: int  # штук
    value: Decimal  # стоимость имущества: цена × штук (без цены — не входит)
    without_price: int


def _out(db: Session, pledges: list[AssetPledge]) -> list[PledgeOut]:
    if not pledges:
        return []
    ids = [p.id for p in pledges]
    stats = {row.pledge_id: row for row in db.execute(
        select(AssetItem.pledge_id, func.count().label("items"), func.coalesce(func.sum(AssetItem.quantity), 0).label("qty"),
               func.coalesce(func.sum(AssetItem.purchase_price * AssetItem.quantity), 0).label("value"),
               func.count().filter(AssetItem.purchase_price.is_(None)).label("no_price"))
        .where(AssetItem.pledge_id.in_(ids)).group_by(AssetItem.pledge_id))}
    names = dict(db.execute(select(Counterparty.id, Counterparty.name).where(
        Counterparty.id.in_({p.counterparty_id for p in pledges}))).all())
    entities = dict(db.execute(select(LegalEntity.id, LegalEntity.short_name).where(
        LegalEntity.id.in_({p.legal_entity_id for p in pledges if p.legal_entity_id}))).all())
    result = []
    for p in pledges:
        st = stats.get(p.id)
        result.append(PledgeOut(
            id=p.id, counterparty_id=p.counterparty_id, counterparty_name=names.get(p.counterparty_id, ""),
            legal_entity_id=p.legal_entity_id, legal_entity_name=entities.get(p.legal_entity_id, ""), number=p.number,
            pledge_date=p.pledge_date, amount=p.amount, status=p.status, status_title=PLEDGE_STATUSES[p.status],
            closed_on=p.closed_on, note=p.note, items=st.items if st else 0, quantity=int(st.qty) if st else 0,
            value=Decimal(st.value).quantize(ZERO) if st else ZERO, without_price=st.no_price if st else 0))
    return result


def _check(db: Session, organization_id: int, body: PledgeIn) -> None:
    cp = db.get(Counterparty, body.counterparty_id)
    if cp is None or cp.organization_id != organization_id:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Залогодержатель: не найден в организации")
    if body.legal_entity_id is not None:
        le = db.get(LegalEntity, body.legal_entity_id)
        if le is None or le.organization_id != organization_id:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Юрлицо: не найдено в организации")
    if body.status == "closed" and body.closed_on is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Укажите дату снятия залога")


def _pledge(db: Session, user, pledge_id: int) -> AssetPledge:
    pledge = db.get(AssetPledge, pledge_id)
    if pledge is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Залог не найден")
    try:
        get_organization_for(db, user, pledge.organization_id, Perm.ASSETS_EDIT)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Залог не найден") from None
        raise
    return pledge


@router.get("/organizations/{organization_id}/asset-pledges", response_model=list[PledgeOut])
def list_pledges(organization_id: int, user: CurrentUser, db: DbSession):
    Scope(db, user, organization_id)  # право на имущество
    pledges = list(db.scalars(select(AssetPledge).where(AssetPledge.organization_id == organization_id)
                              .order_by(AssetPledge.status, AssetPledge.pledge_date.desc().nulls_last(), AssetPledge.id)))
    return _out(db, pledges)


@router.post("/organizations/{organization_id}/asset-pledges", response_model=PledgeOut, status_code=201)
def create_pledge(organization_id: int, body: PledgeIn, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    _check(db, organization_id, body)
    pledge = AssetPledge(organization_id=organization_id, created_by=user.id, **body.model_dump())
    db.add(pledge)
    db.commit()
    return _out(db, [pledge])[0]


@router.put("/asset-pledges/{pledge_id}", response_model=PledgeOut)
def update_pledge(pledge_id: int, body: PledgeIn, user: CurrentUser, db: DbSession):
    pledge = _pledge(db, user, pledge_id)
    _check(db, pledge.organization_id, body)
    for key, value in body.model_dump().items():
        setattr(pledge, key, value)
    if pledge.status != "closed":
        pledge.closed_on = None
    db.commit()
    return _out(db, [pledge])[0]


@router.delete("/asset-pledges/{pledge_id}", status_code=204)
def delete_pledge(pledge_id: int, user: CurrentUser, db: DbSession) -> Response:
    pledge = _pledge(db, user, pledge_id)
    if db.scalar(select(AssetItem.id).where(AssetItem.pledge_id == pledge.id).limit(1)):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="В залоге есть имущество — снимите его с залога или отметьте залог «снят»")
    db.delete(pledge)
    db.commit()
    return Response(status_code=204)


# --- отметить имущество по списку номеров (docs/TZ.md, раздел 40, «Детали 34.2») ---

MAX_FILE = 10 * 1024 * 1024


class MatchItemOut(BaseModel):
    file_number: str  # номер, как в файле
    id: int
    number: str
    name: str
    status: str  # will — будет отмечено; already — уже в этом залоге; other — в другом залоге (перенесём); disposed — выбыло
    other_pledge: str = ""


class MatchOut(BaseModel):
    numbers: int  # номеров в файле
    items: list[MatchItemOut]
    missing: list[str]  # номера, которых нет в реестре
    marked: int  # отмечено (при dry_run — будет отмечено)
    in_pledge_not_in_file: int  # в этом залоге, но нет в списке (не меняются)


@router.post("/asset-pledges/{pledge_id}/match", response_model=MatchOut)
async def match_pledge(pledge_id: int, request: Request, user: CurrentUser, db: DbSession, dry_run: bool = True):
    """Тело — файл со списком номеров (текст или Excel). dry_run — только показать, что будет отмечено."""
    pledge = _pledge(db, user, pledge_id)
    scope = Scope(db, user, pledge.organization_id)
    raw = await request.body()
    if len(raw) > MAX_FILE:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Файл больше 10 МБ")
    found = matcher.match(db, pledge.organization_id, raw)
    if not found.numbers:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="В файле не найдено номеров вида «БП-001412»")
    labels = service.Labels.load(db, pledge.organization_id)
    out: list[MatchItemOut] = []
    to_mark: dict[int, AssetItem] = {}
    for file_number, items in found.found.items():
        for item in items:
            if not scope.visible(item):
                continue
            if item.status == "disposed":
                state = "disposed"
            elif item.pledge_id == pledge.id:
                state = "already"
            else:
                state = "other" if item.pledge_id else "will"
                to_mark[item.id] = item
            out.append(MatchItemOut(file_number=file_number, id=item.id, number=item.number, name=item.name,
                                    status=state, other_pledge=labels.pledges.get(item.pledge_id, "") if state == "other" else ""))
    listed = {i.id for i in out}
    extra = db.scalar(select(func.count()).select_from(AssetItem).where(
        AssetItem.pledge_id == pledge.id, AssetItem.id.notin_(listed or {0})))
    if not dry_run:
        for item in to_mark.values():
            before = service.snapshot(item)
            item.pledge_id = pledge.id
            details = service.changes_text(labels, before, {"pledge_id": pledge.id})
            if details:
                service.event(db, item, user, "bulk_edited", details + " (по списку номеров)")
        db.commit()
    return MatchOut(numbers=len(found.numbers), items=out, missing=found.missing, marked=len(to_mark),
                    in_pledge_not_in_file=extra or 0)
