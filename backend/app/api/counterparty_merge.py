"""Объединение поставщиков по файлу сопоставления и другие названия контрагентов (docs/TZ.md, раздел 37,
«Детали 29.6»). Объединять — право правки справочников и проводить; запомнить другое название — право проводить."""

from typing import Literal

from fastapi import APIRouter, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.access import forbid_scoped, get_organization_for
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import Counterparty, CounterpartyMerge, User
from app.services import counterparty_merge as service
from app.services.excel_import import ExcelError

router = APIRouter(prefix="/api", tags=["Контрагенты"])


def _merger(db, user, organization_id: int) -> None:
    get_organization_for(db, user, organization_id, Perm.EDIT_REFERENCE)
    get_organization_for(db, user, organization_id, Perm.POST)
    forbid_scoped(db, user, organization_id)


def _422(text) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(text))


@router.post("/organizations/{organization_id}/supplier-match/preview")
async def preview(organization_id: int, request: Request, user: CurrentUser, db: DbSession) -> dict:
    """Тело — заполненный файл «Сопоставление поставщиков». Ничего не меняет."""
    _merger(db, user, organization_id)
    raw = await request.body()
    try:
        plan = service.read_match(db, organization_id, raw)
    except ExcelError as exc:
        raise _422(exc) from None
    return {"rows": [vars(r) for r in plan.rows]}


class ApplyRow(BaseModel):
    source_id: int
    source_name: str = Field("", max_length=500)
    action: Literal["merge", "rename"]
    target_id: int | None = None
    target_name: str = Field("", max_length=500)


class ApplyIn(BaseModel):
    rows: list[ApplyRow] = Field(max_length=2000)


class ApplyOut(BaseModel):
    merged: int
    renamed: int
    errors: list[str]
    done: list[str]


@router.post("/organizations/{organization_id}/supplier-match/apply", response_model=ApplyOut)
def apply(organization_id: int, body: ApplyIn, user: CurrentUser, db: DbSession):
    _merger(db, user, organization_id)
    result = service.apply_match(db, organization_id, user, [r.model_dump() for r in body.rows])
    db.commit()
    return ApplyOut(**vars(result))


class AliasIn(BaseModel):
    name: str = Field(min_length=1, max_length=500)
    counterparty_id: int


@router.post("/organizations/{organization_id}/counterparty-aliases", status_code=201)
def add_alias(organization_id: int, body: AliasIn, user: CurrentUser, db: DbSession) -> dict:
    """«Этот поставщик из файла — существующий контрагент»: название запоминается за контрагентом."""
    get_organization_for(db, user, organization_id, Perm.POST)
    forbid_scoped(db, user, organization_id)
    cp = db.get(Counterparty, body.counterparty_id)
    if cp is None or cp.organization_id != organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Контрагент не найден")
    other = service.find_by_name(db, organization_id, body.name, exclude=cp.id)
    if any(service._norm_name(body.name) in {service._norm_name(o.name), service._norm_name(o.full_name)} for o in other):
        raise _422(f"«{body.name}» — название другого контрагента; объедините их через файл сопоставления")
    service.remember_name(db, organization_id, cp.id, body.name, user)
    db.commit()
    return {"name": body.name, "counterparty_id": cp.id, "counterparty_name": cp.name}


@router.get("/organizations/{organization_id}/counterparty-merges")
def merges(organization_id: int, user: CurrentUser, db: DbSession) -> list[dict]:
    """История объединений и переименований."""
    get_organization_for(db, user, organization_id, Perm.VIEW)
    users = {u.id: u.full_name for u in db.scalars(select(User))}
    rows = db.scalars(select(CounterpartyMerge).where(CounterpartyMerge.organization_id == organization_id)
                      .order_by(CounterpartyMerge.id.desc()).limit(1000))
    return [{"at": m.at, "action": m.action, "source_name": m.source_name, "source_inn": m.source_inn,
             "target_id": m.target_id, "target_name": m.target_name, "details": m.details,
             "user_name": users.get(m.user_id, "")} for m in rows]
