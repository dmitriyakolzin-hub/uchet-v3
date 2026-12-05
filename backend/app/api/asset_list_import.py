"""Загрузка общего списка имущества (docs/TZ.md, раздел 38, «Детали 30.2»): разбор с подсказками и загрузка
по выбранным соответствиям. Право — завести имущество (ASSETS_EDIT) и проводить (POST): создаются контрагенты,
договоры лизинга и залоги."""

import base64
import binascii
import datetime as dt
from decimal import Decimal
from typing import Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field

from app.api.access import get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.services import asset_list_import as service
from app.services.excel_import import ExcelError

router = APIRouter(prefix="/api", tags=["Имущество"])

MAX_BYTES = 20 * 1024 * 1024


def _check(db, user, organization_id: int) -> None:
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    get_organization_for(db, user, organization_id, Perm.POST)


def _422(exc) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc))


@router.post("/organizations/{organization_id}/import/asset-list/preview")
async def preview(organization_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict:
    """Тело — файл Excel как есть. Ничего не записывает."""
    _check(db, user, organization_id)
    raw = await request.body()
    if len(raw) > MAX_BYTES:
        raise _422("Файл больше 20 МБ")
    try:
        return service.preview(db, organization_id, raw)
    except ExcelError as exc:
        raise _422(exc) from None


class SheetIn(BaseModel):
    load: bool = False
    legal_entity_id: int | None = None
    category_id: int | None = None


class PlaceIn(BaseModel):
    cfo_id: int | None = None
    warehouse_id: int | None = None


class PartyIn(BaseModel):
    kind: Literal["leasing", "own"] = "own"
    action: Literal["use", "create", "note"] = "note"
    counterparty_id: int | None = None
    create_name: str = Field("", max_length=255)


class PledgeIn(BaseModel):
    action: Literal["create", "skip"] = "skip"
    counterparty_id: int | None = None
    number: str = Field("", max_length=100)
    pledge_date: dt.date | None = None
    amount: Decimal | None = Field(None, ge=0, max_digits=18, decimal_places=2)


class ApplyIn(BaseModel):
    file_b64: str
    sheets: dict[Literal["leasing", "os"], SheetIn] = {}
    places: dict[str, PlaceIn] = {}
    lessors: dict[str, PartyIn] = {}
    suppliers: dict[str, PartyIn] = {}
    employees: dict[str, int | None] = {}
    pledges: dict[str, PledgeIn] = {}
    split: list[str] = []
    update_existing: bool = False
    dry_run: bool = False


class ApplyOut(BaseModel):
    dry_run: bool
    cards: int
    pieces: int
    created: int
    updated: int
    skipped: int
    counterparties: int
    contracts: int
    pledges: int
    errors: list[str]


@router.post("/organizations/{organization_id}/import/asset-list", response_model=ApplyOut)
def apply(organization_id: int, body: ApplyIn, user: CurrentUser, db: DbSession):
    _check(db, user, organization_id)
    try:
        raw = base64.b64decode(body.file_b64, validate=True)
    except (binascii.Error, ValueError):
        raise _422("Файл передан с ошибкой") from None
    if len(raw) > MAX_BYTES:
        raise _422("Файл больше 20 МБ")
    mapping = body.model_dump(mode="json", exclude={"file_b64", "dry_run"})
    try:
        result = service.apply(db, organization_id, user, raw, mapping)
    except (ExcelError, service.ListImportError) as exc:
        db.rollback()
        raise _422(exc) from None
    if body.dry_run:
        db.rollback()
    else:
        db.commit()
    return ApplyOut(dry_run=body.dry_run, **vars(result))
