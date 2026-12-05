"""Движение имущества (docs/TZ.md, раздел 28, «Детали 19.1»): реестр, карточка единицы, история, файлы, Excel.

Смотреть — право ASSETS (руководитель ЦФО — своей ветки, МОЛ — только своё); заводить и править — ASSETS_EDIT.
"""

import datetime as dt
from decimal import Decimal
from pathlib import PurePosixPath
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import APIRouter, HTTPException, Query, Request, Response, status
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.access import (
    branch_ids,
    cfo_scope,
    executor_scope,
    get_organization_for,
    org_permissions,
    role_in,
    view_grants,
)
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import ROLE_TITLES, Perm, Role
from app.models import AssetEvent, AssetItem, AssetItemFile, Executor, Membership, Operation, User
from app.models.asset import ACCOUNTING, ASSET_STATUSES, OWNERSHIP, AssetRequest
from app.services import asset_accounting as accounting
from app.services import asset_disposal, asset_operation
from app.services import assets as service
from app.services.journal import JournalError
from app.services.excel_import import XLSX_TYPE, ExcelError

router = APIRouter(prefix="/api", tags=["Имущество"])

Price = Annotated[Decimal, Field(ge=0, max_digits=18, decimal_places=2)]
ManualStatus = Literal["stock", "in_use", "repair"]


class ItemIn(BaseModel):
    name: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=30)] = ""  # пусто — присвоится сам
    category_id: int | None = None
    ownership: Literal["own", "leasing", "rent"] = "own"
    legal_entity_id: int | None = None
    serial_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)] = ""
    cfo_id: int | None = None
    warehouse_id: int | None = None
    employee_id: int | None = None
    status: ManualStatus = "stock"
    purchase_price: Price | None = None
    acquired_on: dt.date | None = None
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=2000)] = ""
    lease_contract_id: int | None = None  # договор лизинга (21.2); при правке меняется, только если передан
    # 30.1: количество в карточке, другие номера, год выпуска, поставщик, залог
    quantity: Annotated[int, Field(ge=1, le=1_000_000)] = 1
    accounting_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=50)] = ""
    onec_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=50)] = ""
    lessor_number: Annotated[str, StringConstraints(strip_whitespace=True, max_length=50)] = ""
    year_made: Annotated[int, Field(ge=1900, le=2100)] | None = None
    supplier_id: int | None = None
    pledge_id: int | None = None


class CreateIn(ItemIn):
    count: Annotated[int, Field(ge=1, le=service.MAX_COUNT)] = 1  # сколько одинаковых единиц


class BulkIn(BaseModel):
    """Групповое изменение: меняются только переданные поля (null — очистить склад или МОЛ)."""

    ids: Annotated[list[int], Field(min_length=1, max_length=service.MAX_COUNT)]
    cfo_id: int | None = None
    warehouse_id: int | None = None
    employee_id: int | None = None
    category_id: int | None = None
    status: ManualStatus | None = None
    lease_contract_id: int | None = None  # привязать к договору лизинга (null — отвязать)
    pledge_id: int | None = None  # в залог (null — снять с залога)


class FileOut(BaseModel):
    id: int
    filename: str
    size: int
    uploaded_at: dt.datetime


class ItemOut(BaseModel):
    id: int
    organization_id: int
    number: str
    name: str
    category_id: int | None
    category_name: str
    ownership: str
    ownership_title: str
    legal_entity_id: int | None
    legal_entity_name: str
    serial_number: str
    cfo_id: int | None
    cfo_name: str
    warehouse_id: int | None
    warehouse_name: str
    employee_id: int | None
    employee_name: str
    status: str
    status_title: str
    purchase_price: Decimal | None
    upgraded_price: Decimal | None
    lease_remaining: Decimal | None
    lease_contract_id: int | None = None
    lease_contract_name: str = ""
    acquired_on: dt.date | None
    note: str
    fixed_asset_id: int | None
    files: list[FileOut] = []
    mine: bool = False  # МОЛ — сотрудник, связанный с текущим пользователем
    # учёт (шаг 19.4)
    accounting: str | None = None
    accounting_title: str = ""
    accounted_on: dt.date | None = None
    accounting_operation_id: int | None = None
    accounting_operation_number: int | None = None
    supplier_id: int | None = None  # поставщик: из карточки или из заявки на имущество (для постановки на учёт)
    supplier_name: str = ""
    supplier_contract_id: int | None = None
    source_cost_kind: str | None = None  # вид затрат заявки (21.3): opex — статья расходов при постановке на учёт
    source_article_id: int | None = None
    in_transfer: bool = False  # в неподтверждённом перемещении (шаг 19.5)
    in_disposal: bool = False  # в выбытии на согласовании (шаг 19.6)
    quantity: int = 1
    accounting_number: str = ""
    onec_number: str = ""
    lessor_number: str = ""
    year_made: int | None = None
    pledge_id: int | None = None
    pledge_name: str = ""


class EventOut(BaseModel):
    at: dt.datetime
    user_name: str
    action: str
    details: str


class MemberOut(BaseModel):
    user_id: int
    name: str
    role_title: str


# --- доступ ---


class Scope:
    """Что пользователь видит в организации: всё, ветку ЦФО, имущество своего ЦФУ или только своё (МОЛ).

    Имущество ЦФУ (docs/TZ.md, раздел 30, «Детали 22.3») — единицы, у которых МОЛ — сотрудник, закреплённый за ЦФУ
    руководителя или его исполнителями (поле «Сотрудник» у ЦФУ)."""

    def __init__(self, db: Session, user: User, organization_id: int):
        self.all_assets = view_grants(db, user, organization_id)[1]  # «видит всё имущество» (22.6)
        if not (self.all_assets and role_in(db, user, organization_id) is not None):
            get_organization_for(db, user, organization_id, Perm.ASSETS)
        self.user_id = user.id
        self.own = service.own_employee_ids(db, user, organization_id)
        membership = role_in(db, user, organization_id)
        self.only_own = not user.is_admin and membership is not None and membership.role == Role.MOL
        root = cfo_scope(db, user, organization_id)
        self.branch = branch_ids(db, root) if root is not None else None
        executors = executor_scope(db, user, organization_id)
        self.executor_employees = None if executors is None else set(db.scalars(
            select(Executor.employee_id).where(Executor.id.in_(executors), Executor.employee_id.is_not(None))))
        self.can_edit = Perm.ASSETS_EDIT in org_permissions(db, user, organization_id)
        self.is_aho = service.is_aho(db, user, organization_id)

    def visible(self, item: AssetItem) -> bool:
        if self.all_assets:
            return True
        if self.only_own:
            return item.employee_id in self.own
        if self.branch is not None:
            return item.cfo_id in self.branch or item.employee_id in self.own
        if self.executor_employees is not None:
            return item.employee_id in self.executor_employees or item.employee_id in self.own
        return True

    def condition(self):
        if self.all_assets:
            return None
        if self.only_own:
            return AssetItem.employee_id.in_(self.own or [0])
        if self.branch is not None:
            return AssetItem.cfo_id.in_(self.branch) | AssetItem.employee_id.in_(self.own or [0])
        if self.executor_employees is not None:
            return AssetItem.employee_id.in_((self.executor_employees | set(self.own)) or [0])
        return None

    def can_move(self, item: AssetItem) -> bool:
        """Передать: АХО (право правки), МОЛ — своё, руководитель ЦФО — своей ветки, руководитель ЦФУ — своего ЦФУ."""
        return (self.can_edit or item.employee_id in self.own
                or (self.branch is not None and item.cfo_id in self.branch)
                or (self.executor_employees is not None and item.employee_id in self.executor_employees))

    def receives(self, to_cfo_id: int | None, to_employee_id: int | None) -> bool:
        """Принять перемещение: получатель-МОЛ, руководитель ЦФО (место — в его ветке), руководитель ЦФУ
        (новый МОЛ — сотрудник его ЦФУ)."""
        return ((to_employee_id is not None and to_employee_id in self.own)
                or (self.branch is not None and to_cfo_id in self.branch)
                or (self.executor_employees is not None and to_employee_id in self.executor_employees))


def _item(db: Session, user: User, item_id: int, edit: bool = False) -> tuple[AssetItem, Scope]:
    item = db.get(AssetItem, item_id)
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, detail="Единица имущества не найдена")
    if item is None:
        raise not_found
    try:
        scope = Scope(db, user, item.organization_id)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise not_found from None
        raise
    if not scope.visible(item):
        raise not_found
    if edit and not scope.can_edit:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Недостаточно прав")
    return item, scope


def _out(db: Session, items: list[AssetItem], scope: Scope) -> list[ItemOut]:
    if not items:
        return []
    labels = service.Labels.load(db, items[0].organization_id)
    files: dict[int, list[FileOut]] = {}
    for f in db.execute(select(AssetItemFile.id, AssetItemFile.item_id, AssetItemFile.filename, AssetItemFile.size,
                               AssetItemFile.uploaded_at).where(AssetItemFile.item_id.in_([i.id for i in items]))
                        .order_by(AssetItemFile.id)).all():
        files.setdefault(f.item_id, []).append(FileOut(id=f.id, filename=f.filename, size=f.size,
                                                       uploaded_at=f.uploaded_at))
    lease = accounting.lease_remaining(db, items)
    moving = asset_operation.pending_item_ids(db, items[0].organization_id)
    leaving = asset_disposal.pending_item_ids(db, items[0].organization_id)
    op_numbers = dict(db.execute(select(Operation.id, Operation.number).where(
        Operation.id.in_({i.accounting_operation_id for i in items if i.accounting_operation_id}))).all())
    sources: dict[int, AssetRequest | None] = {}
    for i in items:
        if i.receipt_id is not None and i.receipt_id not in sources:
            sources[i.receipt_id] = accounting.source_request(db, i)

    def supplier_of(i: AssetItem) -> int | None:  # из карточки, иначе из заявки на имущество
        src = sources.get(i.receipt_id)
        return i.supplier_id or (src.counterparty_id if src else None)

    return [ItemOut(
        id=i.id, organization_id=i.organization_id, number=i.number, name=i.name, category_id=i.category_id,
        category_name=labels.categories.get(i.category_id, ""), ownership=i.ownership,
        ownership_title=OWNERSHIP[i.ownership], legal_entity_id=i.legal_entity_id,
        legal_entity_name=labels.entities.get(i.legal_entity_id, ""), serial_number=i.serial_number, cfo_id=i.cfo_id,
        cfo_name=labels.cfos.get(i.cfo_id, ""), warehouse_id=i.warehouse_id,
        warehouse_name=labels.warehouses.get(i.warehouse_id, ""), employee_id=i.employee_id,
        employee_name=labels.employees.get(i.employee_id, ""), status=i.status, status_title=ASSET_STATUSES[i.status],
        purchase_price=i.purchase_price, upgraded_price=i.upgraded_price,
        lease_remaining=lease.get(i.id, i.lease_remaining), lease_contract_id=i.lease_contract_id,
        lease_contract_name=labels.contracts.get(i.lease_contract_id, ""),
        acquired_on=i.acquired_on, note=i.note, fixed_asset_id=i.fixed_asset_id, files=files.get(i.id, []),
        mine=i.employee_id in scope.own, accounting=i.accounting,
        accounting_title=ACCOUNTING.get(i.accounting or "", ""), accounted_on=i.accounted_on,
        accounting_operation_id=i.accounting_operation_id,
        accounting_operation_number=op_numbers.get(i.accounting_operation_id),
        supplier_id=supplier_of(i), supplier_name=labels.counterparties.get(supplier_of(i), ""),
        quantity=i.quantity, accounting_number=i.accounting_number, onec_number=i.onec_number,
        lessor_number=i.lessor_number, year_made=i.year_made, pledge_id=i.pledge_id,
        pledge_name=labels.pledges.get(i.pledge_id, ""),
        supplier_contract_id=(src.contract_id if (src := sources.get(i.receipt_id)) else None),
        source_cost_kind=(src.cost_kind if src else None),
        source_article_id=(src.budget_article_id if src else None), in_transfer=i.id in moving, in_disposal=i.id in leaving,
    ) for i in items]


def _commit(db: Session) -> None:
    try:
        db.commit()
    except Exception:
        db.rollback()
        raise


def _validate(db: Session, item: AssetItem) -> None:
    try:
        service.validate(db, item)
    except service.AssetError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None


# --- реестр ---


def _query(db: Session, organization_id: int, scope: Scope, *, legal_entity_id=None, cfo_id=None, employee_id=None,
           category_id=None, status_=None, ownership=None, search=None, mine=False, lease_contract_id=None,
           pledge_id=None):
    query = select(AssetItem).where(AssetItem.organization_id == organization_id)
    condition = scope.condition()
    if condition is not None:
        query = query.where(condition)
    if legal_entity_id is not None:
        query = query.where(AssetItem.legal_entity_id == legal_entity_id)
    if cfo_id is not None:  # место — вместе с подчинёнными ЦФО
        query = query.where(AssetItem.cfo_id.in_(branch_ids(db, cfo_id)))
    if employee_id is not None:
        query = query.where(AssetItem.employee_id == employee_id)
    if category_id is not None:
        query = query.where(AssetItem.category_id == category_id)
    if status_:
        query = query.where(AssetItem.status.in_(status_.split(",")))
    if ownership:
        query = query.where(AssetItem.ownership == ownership)
    if lease_contract_id is not None:
        query = query.where(AssetItem.lease_contract_id == lease_contract_id)
    if pledge_id is not None:
        query = query.where(AssetItem.pledge_id == pledge_id)
    if search:
        query = query.where(service.search_condition(search))
    if mine:
        query = query.where(AssetItem.employee_id.in_(scope.own or [0]))
    return query.order_by(AssetItem.number)


def _filters(legal_entity_id: int | None = None, cfo_id: int | None = None, employee_id: int | None = None,
             category_id: int | None = None, status_: Annotated[str | None, Query(alias="status")] = None,
             ownership: Literal["own", "leasing", "rent"] | None = None, search: str | None = None,
             mine: bool = False, lease_contract_id: int | None = None, pledge_id: int | None = None) -> dict:
    return {"legal_entity_id": legal_entity_id, "cfo_id": cfo_id, "employee_id": employee_id,
            "category_id": category_id, "status_": status_, "ownership": ownership, "search": search, "mine": mine,
            "lease_contract_id": lease_contract_id, "pledge_id": pledge_id}


@router.get("/organizations/{organization_id}/asset-items", response_model=list[ItemOut])
def list_items(organization_id: int, user: CurrentUser, db: DbSession, legal_entity_id: int | None = None,
               cfo_id: int | None = None, employee_id: int | None = None, category_id: int | None = None,
               status_: Annotated[str | None, Query(alias="status")] = None,
               ownership: Literal["own", "leasing", "rent"] | None = None, search: str | None = None,
               mine: bool = False, lease_contract_id: int | None = None, pledge_id: int | None = None):
    scope = Scope(db, user, organization_id)
    if service.ensure(db, organization_id):  # новые карточки ОС → единицы
        db.commit()
    filters = _filters(legal_entity_id, cfo_id, employee_id, category_id, status_, ownership, search, mine,
                       lease_contract_id, pledge_id)
    items = list(db.scalars(_query(db, organization_id, scope, **filters)))
    return _out(db, items, scope)


@router.get("/organizations/{organization_id}/asset-items.xlsx")
def download_registry(organization_id: int, user: CurrentUser, db: DbSession, legal_entity_id: int | None = None,
                      cfo_id: int | None = None, employee_id: int | None = None, category_id: int | None = None,
                      status_: Annotated[str | None, Query(alias="status")] = None,
                      ownership: Literal["own", "leasing", "rent"] | None = None, search: str | None = None,
                      mine: bool = False, lease_contract_id: int | None = None, pledge_id: int | None = None):
    scope = Scope(db, user, organization_id)
    filters = _filters(legal_entity_id, cfo_id, employee_id, category_id, status_, ownership, search, mine,
                       lease_contract_id, pledge_id)
    items = list(db.scalars(_query(db, organization_id, scope, **filters)))
    content = service.registry_xlsx(db, items, organization_id)
    return Response(content, media_type=XLSX_TYPE, headers={"Content-Disposition": 'attachment; filename="assets.xlsx"'})


@router.post("/organizations/{organization_id}/asset-items", response_model=list[ItemOut], status_code=201)
def create_items(organization_id: int, body: CreateIn, user: CurrentUser, db: DbSession):
    """count одинаковых единиц; номер — только у одной единицы, иначе присваиваются сами."""
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    scope = Scope(db, user, organization_id)
    data = body.model_dump(exclude={"count", "number"})
    if body.number and body.count > 1:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Инвентарный № указывается только для одной единицы")
    numbers = [body.number] if body.number else service.next_numbers(db, organization_id, body.count)
    items = []
    for number in numbers:
        item = AssetItem(organization_id=organization_id, number=number, created_by=user.id, **data)
        _validate(db, item)
        db.add(item)
        db.flush()
        service.event(db, item, user, "created")
        items.append(item)
    _commit(db)
    return _out(db, items, scope)


@router.get("/asset-items/{item_id}", response_model=ItemOut)
def get_item(item_id: int, user: CurrentUser, db: DbSession):
    item, scope = _item(db, user, item_id)
    return _out(db, [item], scope)[0]


@router.put("/asset-items/{item_id}", response_model=ItemOut)
def update_item(item_id: int, body: ItemIn, user: CurrentUser, db: DbSession):
    item, scope = _item(db, user, item_id, edit=True)
    if item.status == "disposed":
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Единица выбыла — карточка не меняется")
    data = body.model_dump()
    if "lease_contract_id" not in body.model_fields_set:
        data.pop("lease_contract_id")
    if not data["number"]:
        data["number"] = item.number
    before = service.snapshot(item)
    for key, value in data.items():
        setattr(item, key, value)
    _validate(db, item)
    data["ownership"] = item.ownership  # с договором лизинга — «лизинг»
    details = service.changes_text(service.Labels.load(db, item.organization_id), before, data)
    if details:
        service.event(db, item, user, "edited", details)
    _commit(db)
    db.refresh(item)
    return _out(db, [item], scope)[0]


@router.delete("/asset-items/{item_id}", status_code=204)
def delete_item(item_id: int, user: CurrentUser, db: DbSession) -> Response:
    """Удалить заведённую по ошибке единицу (не связанную с карточкой ОС)."""
    item, _ = _item(db, user, item_id, edit=True)
    if item.fixed_asset_id is not None or item.accounting is not None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Единица поставлена на учёт — сначала снимите с учёта")
    db.delete(item)
    _commit(db)
    return Response(status_code=204)


@router.post("/organizations/{organization_id}/asset-items/bulk", response_model=list[ItemOut])
def bulk_update(organization_id: int, body: BulkIn, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    scope = Scope(db, user, organization_id)
    changes = {k: getattr(body, k) for k in body.model_fields_set if k != "ids"}
    if not changes:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Не выбрано, что изменить")
    items = list(db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id,
                                                    AssetItem.id.in_(body.ids)).order_by(AssetItem.number)))
    if len(items) != len(set(body.ids)) or not all(scope.visible(i) for i in items):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Часть единиц не найдена")
    labels = service.Labels.load(db, organization_id)
    for item in items:
        if item.status == "disposed":
            db.rollback()
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"{item.number} выбыла — не меняется")
        before = service.snapshot(item)
        for key, value in changes.items():
            setattr(item, key, value)
        _validate(db, item)  # с договором лизинга владение становится «лизинг»
        details = service.changes_text(labels, before, {**changes, "ownership": item.ownership})
        if details:
            service.event(db, item, user, "bulk_edited", details)
    _commit(db)
    return _out(db, items, scope)


@router.get("/asset-items/{item_id}/events", response_model=list[EventOut])
def item_events(item_id: int, user: CurrentUser, db: DbSession):
    item, _ = _item(db, user, item_id)
    rows = db.execute(select(AssetEvent, User).outerjoin(User, User.id == AssetEvent.user_id)
                      .where(AssetEvent.item_id == item.id).order_by(AssetEvent.id)).all()
    return [EventOut(at=e.at, user_name=(u.full_name or u.login) if u else "система", action=e.action,
                     details=e.details) for e, u in rows]


# --- Excel: ввод имеющегося имущества ---


@router.get("/organizations/{organization_id}/import/templates/asset-items.xlsx")
def asset_template(organization_id: int, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    return Response(service.registry_xlsx(db, None, organization_id), media_type=XLSX_TYPE,
                    headers={"Content-Disposition": 'attachment; filename="assets_template.xlsx"'})


class ImportOut(BaseModel):
    rows: int
    created: int
    errors: list[tuple[int, str]]


@router.post("/organizations/{organization_id}/import/asset-items", response_model=ImportOut)
async def import_items(organization_id: int, request: Request, user: CurrentUser, db: DbSession):
    """Тело запроса — файл Excel как есть; строки с ошибками не загружаются."""
    get_organization_for(db, user, organization_id, Perm.ASSETS_EDIT)
    raw = await request.body()
    try:
        result = service.import_items(db, organization_id, user, raw)
    except ExcelError as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None
    db.commit()
    return ImportOut(rows=result.rows, created=result.created, errors=[(e.row, e.error) for e in result.errors])


# --- файлы единицы: акт, фото, паспорт ---

MAX_FILE_BYTES = 10 * 1024 * 1024
FILE_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
              ".xlsx": XLSX_TYPE, ".xls": "application/vnd.ms-excel", ".doc": "application/msword",
              ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}


@router.post("/asset-items/{item_id}/files", response_model=FileOut, status_code=201)
async def upload_file(item_id: int, filename: Annotated[str, Query(max_length=255)], request: Request,
                      user: CurrentUser, db: DbSession):
    item, _ = _item(db, user, item_id, edit=True)
    name = PurePosixPath(filename.replace("\\", "/")).name.strip()[:255]
    content_type = FILE_TYPES.get(PurePosixPath(name).suffix.lower())
    if not name or content_type is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Можно приложить PDF, JPG, PNG, Excel или Word")
    raw = await request.body()
    if not raw:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Файл пуст")
    if len(raw) > MAX_FILE_BYTES:
        raise HTTPException(status.HTTP_413_CONTENT_TOO_LARGE, detail="Файл больше 10 МБ")
    file = AssetItemFile(item_id=item.id, filename=name, content_type=content_type, size=len(raw), data=raw,
                         uploaded_by=user.id)
    db.add(file)
    service.event(db, item, user, "file", name)
    db.commit()
    db.refresh(file)
    return FileOut(id=file.id, filename=file.filename, size=file.size, uploaded_at=file.uploaded_at)


def _file(db: Session, user: User, file_id: int, edit: bool = False) -> tuple[AssetItemFile, AssetItem]:
    file = db.get(AssetItemFile, file_id)
    if file is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Файл не найден")
    item, _ = _item(db, user, file.item_id, edit=edit)
    return file, item


@router.get("/asset-item-files/{file_id}")
def download_file(file_id: int, user: CurrentUser, db: DbSession):
    file, _ = _file(db, user, file_id)
    return Response(file.data, media_type=file.content_type,
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(file.filename)}"})


@router.delete("/asset-item-files/{file_id}", status_code=204)
def delete_file(file_id: int, user: CurrentUser, db: DbSession) -> Response:
    file, item = _file(db, user, file_id, edit=True)
    service.event(db, item, user, "file_removed", file.filename)
    db.delete(file)
    db.commit()
    return Response(status_code=204)


# --- пользователи организации: для связи сотрудника с пользователем (МОЛ) ---


@router.get("/organizations/{organization_id}/members", response_model=list[MemberOut])
def list_members(organization_id: int, user: CurrentUser, db: DbSession):
    get_organization_for(db, user, organization_id, Perm.EDIT_REFERENCE)
    rows = db.execute(select(User, Membership.role).join(Membership, Membership.user_id == User.id)
                      .where(Membership.organization_id == organization_id, User.is_active)
                      .order_by(User.full_name, User.login)).all()
    return [MemberOut(user_id=u.id, name=u.full_name or u.login, role_title=ROLE_TITLES[Role(role)])
            for u, role in rows]


# --- учёт (шаг 19.4): постановка на учёт бухгалтером, снятие, QR-этикетки ---


class AccountIn(BaseModel):
    ids: Annotated[list[int], Field(min_length=1, max_length=service.MAX_COUNT)]
    kind: Literal["fixed_asset", "expense", "off_balance", "earlier"]
    on_date: dt.date
    counterparty_id: int | None = None  # поставщик: Кт 60.01
    contract_id: int | None = None
    useful_life_months: Annotated[int, Field(ge=1, le=1200)] | None = None  # ОС
    depreciation_item_id: int | None = None  # ОС: статья амортизации (по умолчанию — системная)
    commission_on: dt.date | None = None  # ОС: сразу ввести в эксплуатацию
    expense_account: Literal["26", "44"] = "26"  # малоценка: счёт затрат
    expense_item_id: int | None = None  # малоценка: статья ОПиУ


def _accountant(db: Session, user: User, organization_id: int) -> Scope:
    """Ставит на учёт и снимает бухгалтер, финансовый директор, администратор (право на имущество и проводки)."""
    scope = Scope(db, user, organization_id)
    perms = org_permissions(db, user, organization_id)
    if Perm.ASSETS_EDIT not in perms or Perm.POST not in perms:
        raise HTTPException(status.HTTP_403_FORBIDDEN, detail="Ставит на учёт бухгалтер или финансовый директор")
    return scope


def _accounting_run(db: Session, action) -> None:
    try:
        action()
    except (accounting.AccountingError, JournalError) as exc:
        db.rollback()
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from None


@router.post("/organizations/{organization_id}/asset-items/account", response_model=list[ItemOut])
def account_items(organization_id: int, body: AccountIn, user: CurrentUser, db: DbSession):
    scope = _accountant(db, user, organization_id)
    items = list(db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id,
                                                    AssetItem.id.in_(body.ids)).order_by(AssetItem.number)))
    if len(items) != len(set(body.ids)) or not all(scope.visible(i) for i in items):
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Часть единиц не найдена")
    data = body.model_dump(exclude={"ids"})
    _accounting_run(db, lambda: accounting.account(db, items, user, **data))
    _commit(db)
    return _out(db, items, scope)


@router.post("/asset-items/{item_id}/unaccount", response_model=list[ItemOut])
def unaccount_item(item_id: int, user: CurrentUser, db: DbSession):
    """Снять с учёта ошибочно поставленную единицу (у малоценки — вместе с единицами той же операции)."""
    item, _ = _item(db, user, item_id)
    scope = _accountant(db, user, item.organization_id)
    group: list[AssetItem] = []
    _accounting_run(db, lambda: group.extend(accounting.unaccount(db, item, user)))
    _commit(db)
    return _out(db, group, scope)


class LabelOut(BaseModel):
    id: int
    number: str
    name: str
    place: str
    svg: str


@router.get("/organizations/{organization_id}/asset-labels", response_model=list[LabelOut])
def asset_labels(organization_id: int, user: CurrentUser, db: DbSession,
                 ids: Annotated[list[int], Query(min_length=1, max_length=service.MAX_COUNT)],
                 base: Annotated[str, Query(max_length=200, pattern=r"^https?://[A-Za-z0-9.:\-\[\]]+$")]):
    """QR-этикетки: в коде — ссылка на карточку единицы (base — адрес сайта, откуда открыта страница)."""
    scope = Scope(db, user, organization_id)
    items = [i for i in db.scalars(select(AssetItem).where(AssetItem.organization_id == organization_id,
                                                           AssetItem.id.in_(ids)).order_by(AssetItem.number))
             if scope.visible(i)]
    labels = service.Labels.load(db, organization_id)
    return [LabelOut(id=i.id, number=i.number, name=i.name, place=labels.cfos.get(i.cfo_id, ""),
                     svg=accounting.qr_svg(f"{base}/#/assets?item={i.id}")) for i in items]
