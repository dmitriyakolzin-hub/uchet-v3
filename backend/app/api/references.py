"""Справочники части 1.3б: банки (общие) и справочники организации."""

from fastapi import APIRouter, HTTPException, status
from sqlalchemy import inspect, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import CurrentUser, DbSession, ManagerUser
from app.api.org_resources import OrgResource, Ref, register
from app.core.permissions import Perm
from app.models import (
    Article,
    AssetCategory,
    Bank,
    BankAccount,
    Cfo,
    Contract,
    Counterparty,
    Currency,
    Employee,
    Executor,
    StaffPosition,
    NoteLabel,
    FixedAsset,
    InvestmentProject,
    LegalEntity,
    Membership,
    Nomenclature,
    SalaryProject,
    Unit,
    Warehouse,
)
from app.models.cfo import CFO_LEVELS
from app.schemas import reference as s
from app.services import plan
from app.services.articles import is_group, system_article

router = APIRouter(prefix="/api", tags=["Справочники"])


# --- Банки: общий справочник, изменяет администратор ---


@router.get("/banks", response_model=list[s.BankOut])
def list_banks(_: CurrentUser, db: DbSession) -> list[Bank]:
    return list(db.scalars(select(Bank).order_by(Bank.name)))


@router.post("/banks", response_model=s.BankOut, status_code=201)
def create_bank(body: s.BankCreate, _: ManagerUser, db: DbSession) -> Bank:
    bank = Bank(**body.model_dump())
    db.add(bank)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Банк с таким БИК уже есть") from None
    return bank


@router.patch("/banks/{bank_id}", response_model=s.BankOut)
def update_bank(bank_id: int, body: s.BankUpdate, _: ManagerUser, db: DbSession) -> Bank:
    bank = db.get(Bank, bank_id)
    if bank is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Банк не найден")
    for name, value in body.model_dump(exclude_unset=True).items():
        if value is not None or name == "corr_account":
            setattr(bank, name, value)
    db.commit()
    return bank


# --- Единицы измерения: общий справочник, изменяет администратор ---


@router.get("/units", response_model=list[s.UnitOut])
def list_units(_: CurrentUser, db: DbSession) -> list[Unit]:
    return list(db.scalars(select(Unit).order_by(Unit.name)))


@router.post("/units", response_model=s.UnitOut, status_code=201)
def create_unit(body: s.UnitCreate, _: ManagerUser, db: DbSession) -> Unit:
    unit = Unit(**body.model_dump())
    db.add(unit)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status.HTTP_409_CONFLICT, detail="Единица с таким кодом ОКЕИ уже есть") from None
    return unit


@router.patch("/units/{unit_id}", response_model=s.UnitOut)
def update_unit(unit_id: int, body: s.UnitUpdate, _: ManagerUser, db: DbSession) -> Unit:
    unit = db.get(Unit, unit_id)
    if unit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Единица измерения не найдена")
    for name, value in body.model_dump(exclude_unset=True).items():
        if value is not None:
            setattr(unit, name, value)
    db.commit()
    return unit


# --- Справочники организации ---

LEGAL_ENTITY = Ref(LegalEntity, "Юрлицо")
BANK = Ref(Bank, "Банк", org_scoped=False)
CURRENCY = Ref(Currency, "Валюта", org_scoped=False)
PROJECT = Ref(InvestmentProject, "Инвестпроект")


def _check_contract(db, obj: Contract, creating: bool) -> None:
    if not creating and obj.lease_monthly is not None and any(
        inspect(obj).attrs[key].history.has_changes()
        for key in ("legal_entity_id", "counterparty_id", "kind", "currency_id")
    ):
        raise ValueError("У договора с общими условиями лизинга нельзя менять стороны, вид и валюту")


def _check_counterparty(_db, obj: Counterparty, _creating: bool) -> None:
    s.check_inn_for_kind(obj.kind, obj.inn)


def _check_warehouse(db: Session, warehouse: Warehouse, _creating: bool) -> None:
    """Склад сырья производства — один в организации: отметка снимается с прежнего (docs/TZ.md, раздел 29)."""
    if warehouse.is_raw:
        db.execute(update(Warehouse).where(Warehouse.organization_id == warehouse.organization_id,
                                           Warehouse.id != (warehouse.id or 0), Warehouse.is_raw)
                   .values(is_raw=False))


def _check_nomenclature(db: Session, item: Nomenclature, _creating: bool) -> None:
    """Маршрут до точки продаж (docs/TZ.md, раздел 29, «Детали 20.5»)."""
    from app.services import routes

    try:
        routes.check_item(db, item)
    except routes.RouteError as exc:
        raise ValueError(str(exc)) from None
    if item.id and item.route != "assembled":
        routes.set_components(db, item, [])  # состав — только у доготавливаемого
    if item.id and item.route != "product":
        routes.set_recipe(db, item, [])  # техкарта — только у продукции производства


def _check_cfo(db: Session, cfo: Cfo, creating: bool) -> None:
    """Уровни строго по порядку: Компания → Направление → Филиал → Магазин → Подразделение учёта."""
    parent = db.get(Cfo, cfo.parent_id) if cfo.parent_id else None
    if creating:
        cfo.level = parent.level + 1 if parent else 1
        if cfo.level > 5:
            raise ValueError(f"Ниже уровня «{CFO_LEVELS[5]}» уровней нет")
    elif cfo.level == 1 and parent is not None:
        raise ValueError("ЦФО уровня «Компания» не может входить в другой ЦФО")
    elif cfo.level > 1 and parent is None:
        raise ValueError(f"У ЦФО уровня «{CFO_LEVELS[cfo.level]}» должен быть вышестоящий ЦФО")
    elif parent is not None and parent.level != cfo.level - 1:
        raise ValueError(
            f"ЦФО уровня «{CFO_LEVELS[cfo.level]}» может входить только в ЦФО уровня "
            f"«{CFO_LEVELS[cfo.level - 1]}»"
        )
    if cfo.legal_entity_id is not None and cfo.level != 1:
        raise ValueError("Юрлицо указывается только у ЦФО уровня «Компания»")
    if not cfo.is_active and not creating:
        active_children = db.scalar(
            select(Cfo.id).where(Cfo.parent_id == cfo.id, Cfo.is_active).limit(1)
        )
        if active_children:
            raise ValueError("Сначала переведите в архив подчинённые ЦФО")

    if creating:
        # id нужен заранее: из него строится путь в дереве
        cfo.id = db.scalar(text("SELECT nextval(pg_get_serial_sequence('cfos', 'id'))"))
    new_path = f"{parent.path}.{cfo.id}" if parent else str(cfo.id)
    old_path = cfo.path
    cfo.path = new_path
    if not creating and old_path != new_path:
        # ЦФО перенесён в другую ветку — переносим и всех подчинённых
        db.execute(
            text(
                "UPDATE cfos SET path = CAST(:new AS ltree) || subpath(path, nlevel(CAST(:old AS ltree))) "
                "WHERE path <@ CAST(:old AS ltree) AND id <> :id"
            ),
            {"new": new_path, "old": old_path, "id": cfo.id},
        )


def _check_employee(db, employee: Employee, _creating: bool) -> None:
    if employee.pl_item_id is not None:
        article = db.get(Article, employee.pl_item_id)
        if article is None or not article.is_pl:
            raise ValueError("Статья затрат — только статья ОПиУ")
        if is_group(db, article.id):
            raise ValueError(f"«{article.name}» — группа статей, выберите подстатью")
    if employee.staff_position_id is not None:  # должность по штатке: ЦФО — её, ЦФУ и название — по умолчанию её
        position = db.get(StaffPosition, employee.staff_position_id)
        if position is not None:
            employee.cfo_id = position.cfo_id
            if employee.executor_id is None:
                employee.executor_id = position.executor_id
            if not employee.position:
                employee.position = position.title
    if employee.hired_on and employee.fired_on and employee.fired_on < employee.hired_on:
        raise ValueError("Дата увольнения раньше даты приёма")
    if employee.user_id is not None:  # пользователь — с ролью в этой организации, один сотрудник на пользователя
        if db.get(Membership, (employee.user_id, employee.organization_id)) is None:
            raise ValueError("Пользователь не работает в этой организации")
        taken = db.scalar(select(Employee.id).where(Employee.organization_id == employee.organization_id,
                                                    Employee.user_id == employee.user_id, Employee.id != employee.id))
        if taken:
            raise ValueError("Этот пользователь уже связан с другим сотрудником")


# после ввода в эксплуатацию стоимость, срок и юрлицо меняются только через отмену ввода
FIXED_ASSET_LOCKED = {"legal_entity_id": "юрлицо", "cost": "стоимость", "useful_life_months": "срок"}


def _check_fixed_asset(db, asset: FixedAsset, creating: bool) -> None:
    if asset.pl_item_id is None:
        depreciation = system_article(db, asset.organization_id, "depreciation")
        asset.pl_item_id = depreciation.id if depreciation else None
    if asset.pl_item_id is not None:
        article = db.get(Article, asset.pl_item_id)
        if article is None or not article.is_pl or article.debit_account_id is None:
            raise ValueError("Статья амортизации — статья ОПиУ с шаблоном проводки (счёт затрат в дебете)")
        if is_group(db, article.id):
            raise ValueError(f"«{article.name}» — группа статей, выберите подстатью")
    if not creating and asset.commissioned_on is not None:
        state = inspect(asset)
        changed = [title for name, title in FIXED_ASSET_LOCKED.items()
                   if state.attrs[name].history.has_changes()
                   and state.attrs[name].history.deleted != state.attrs[name].history.added]
        if changed:
            raise ValueError(f"Основное средство введено в эксплуатацию — {', '.join(changed)} не меняются. "
                             "Чтобы исправить, отмените ввод в эксплуатацию")


def _check_executor(db, executor: Executor, _creating: bool) -> None:
    """Два уровня: отдел (без вышестоящего) → исполнитель; у отдела с исполнителями вышестоящего нет."""
    if executor.parent_id is None:
        return
    if executor.parent_id == executor.id:
        raise ValueError("ЦФУ не может подчиняться сам себе")
    parent = db.get(Executor, executor.parent_id)
    if parent.parent_id is not None:
        raise ValueError("ЦФУ — два уровня: отдел → исполнитель; выберите отдел")
    if executor.id is not None and db.scalar(select(Executor.id).where(Executor.parent_id == executor.id).limit(1)):
        raise ValueError("У этого отдела есть исполнители — его нельзя сделать исполнителем другого отдела")


def _check_project(db, project: InvestmentProject, creating: bool) -> None:
    from app.services import investment_projects

    investment_projects.check(db, project, creating)
    if project.start_on and project.finish_on and project.finish_on < project.start_on:
        raise ValueError("Дата окончания раньше даты начала")
    if not creating:
        # ЦФО, ЦФУ или сдвиг оплаты изменились — план инвестиций и оплат в черновиках версий пересобирается
        state = inspect(project)
        if any(state.attrs[f].history.has_changes() for f in ("cfo_id", "executor_id", "payment_lag_months")):
            plan.refresh_project(db, project)


for resource in (
    OrgResource(
        path="bank-accounts", model=BankAccount, title="Расчётный счёт",
        create_schema=s.BankAccountCreate, update_schema=s.BankAccountUpdate, out_schema=s.BankAccountOut,
        conflict_message="У этого юрлица уже есть счёт с таким номером",
        order_by=lambda m: [m.name],
        refs={"legal_entity_id": LEGAL_ENTITY, "bank_id": BANK, "currency_id": CURRENCY},
    ),
    OrgResource(
        path="salary-projects", model=SalaryProject, title="Зарплатный проект",
        create_schema=s.SalaryProjectCreate, update_schema=s.SalaryProjectUpdate,
        out_schema=s.SalaryProjectOut, conflict_message="Такой зарплатный проект уже есть",
        order_by=lambda m: [m.name],
        refs={"legal_entity_id": LEGAL_ENTITY, "bank_id": BANK},
    ),
    OrgResource(
        path="counterparties", model=Counterparty, title="Контрагент",
        create_schema=s.CounterpartyCreate, update_schema=s.CounterpartyUpdate,
        out_schema=s.CounterpartyOut, conflict_message="Контрагент с таким ИНН уже есть",
        order_by=lambda m: [m.name], nullable_fields={"inn", "kpp", "account_number", "bank_id"},
        refs={"bank_id": Ref(Bank, "Банк", org_scoped=False)}, check=_check_counterparty,
        create_perms=(Perm.EDIT_REFERENCE, Perm.POST),
    ),
    OrgResource(
        path="contracts", model=Contract, title="Договор", check=_check_contract,
        create_schema=s.ContractCreate, update_schema=s.ContractUpdate, out_schema=s.ContractOut,
        conflict_message="Такой договор уже есть",
        order_by=lambda m: [m.contract_date.desc().nulls_last(), m.number],
        refs={"counterparty_id": Ref(Counterparty, "Контрагент"), "legal_entity_id": LEGAL_ENTITY,
              "currency_id": CURRENCY, "project_id": PROJECT},
        nullable_fields={"contract_date", "project_id", "deferral_days", "debt_limit"},
        create_perms=(Perm.EDIT_REFERENCE, Perm.POST),
    ),
    OrgResource(
        path="cfos", model=Cfo, title="ЦФО",
        create_schema=s.CfoCreate, update_schema=s.CfoUpdate, out_schema=s.CfoOut,
        conflict_message="ЦФО с таким кодом уже есть",
        order_by=lambda m: [m.path],
        refs={"parent_id": Ref(Cfo, "Вышестоящий ЦФО"), "legal_entity_id": LEGAL_ENTITY},
        nullable_fields={"parent_id", "legal_entity_id", "chain_link"}, check=_check_cfo,
    ),
    OrgResource(
        path="employees", model=Employee, title="Сотрудник",
        create_schema=s.EmployeeCreate, update_schema=s.EmployeeUpdate, out_schema=s.EmployeeOut,
        conflict_message="Сотрудник с таким табельным или внутренним номером уже есть",
        order_by=lambda m: [m.full_name],
        refs={"cfo_id": Ref(Cfo, "ЦФО"), "legal_entity_id": LEGAL_ENTITY,
              "pl_item_id": Ref(Article, "Статья затрат"), "executor_id": Ref(Executor, "ЦФУ"),
              "staff_position_id": Ref(StaffPosition, "Должность по штатке")},
        nullable_fields={"inn", "cfo_id", "hired_on", "fired_on", "legal_entity_id", "pl_item_id", "user_id",
                         "executor_id", "staff_position_id"},
        check=_check_employee,
    ),
    OrgResource(  # категории имущества (docs/TZ.md, раздел 28); добавляют и бухгалтер, оператор АХО
        path="asset-categories", model=AssetCategory, title="Категория имущества",
        create_schema=s.AssetCategoryCreate, update_schema=s.AssetCategoryUpdate, out_schema=s.AssetCategoryOut,
        conflict_message="Такая категория уже есть", order_by=lambda m: [m.name],
        create_perms=(Perm.EDIT_REFERENCE, Perm.ASSETS_EDIT),
    ),
    OrgResource(
        path="nomenclature", model=Nomenclature, title="Номенклатура",
        create_schema=s.NomenclatureCreate, update_schema=s.NomenclatureUpdate,
        out_schema=s.NomenclatureOut, conflict_message="Номенклатура с таким артикулом уже есть",
        order_by=lambda m: [m.name],
        refs={"unit_id": Ref(Unit, "Единица измерения", org_scoped=False), "producer_cfo_id": Ref(Cfo, "Производство")},
        nullable_fields={"route", "producer_cfo_id"},
        check=_check_nomenclature,
    ),
    OrgResource(
        path="note-labels", model=NoteLabel, title="Метка",
        create_schema=s.NoteLabelCreate, update_schema=s.NoteLabelUpdate, out_schema=s.NoteLabelOut,
        conflict_message="Такая метка уже есть",
        order_by=lambda m: [m.name],
    ),
    OrgResource(
        path="warehouses", model=Warehouse, title="Склад",
        create_schema=s.WarehouseCreate, update_schema=s.WarehouseUpdate, out_schema=s.WarehouseOut,
        conflict_message="Такой склад уже есть",
        order_by=lambda m: [m.name],
        refs={"cfo_id": Ref(Cfo, "ЦФО")},
        nullable_fields={"cfo_id"},
        check=_check_warehouse,
    ),
    OrgResource(
        path="executors", model=Executor, title="ЦФУ",
        create_schema=s.ExecutorCreate, update_schema=s.ExecutorUpdate, out_schema=s.ExecutorOut,
        conflict_message="ЦФУ с таким кодом уже есть",
        order_by=lambda m: [m.name],
        refs={"parent_id": Ref(Executor, "Отдел"), "employee_id": Ref(Employee, "Сотрудник")},
        nullable_fields={"parent_id", "employee_id"}, check=_check_executor,
    ),
    OrgResource(
        path="investment-projects", model=InvestmentProject, title="Инвестпроект",
        create_schema=s.ProjectCreate, update_schema=s.ProjectUpdate, out_schema=s.ProjectOut,
        conflict_message="Такой инвестпроект уже есть",
        order_by=lambda m: [m.name],
        refs={"cfo_id": Ref(Cfo, "ЦФО"), "executor_id": Ref(Executor, "ЦФУ"), "parent_id": PROJECT},
        nullable_fields={"executor_id", "start_on", "finish_on", "parent_id"}, check=_check_project,
    ),
    OrgResource(
        path="fixed-assets", model=FixedAsset, title="Основное средство",
        create_schema=s.FixedAssetCreate, update_schema=s.FixedAssetUpdate, out_schema=s.FixedAssetOut,
        conflict_message="Основное средство с таким инвентарным номером уже есть",
        order_by=lambda m: [m.name],
        refs={"cfo_id": Ref(Cfo, "ЦФО"), "legal_entity_id": LEGAL_ENTITY,
              "pl_item_id": Ref(Article, "Статья амортизации"), "project_id": PROJECT},
        nullable_fields={"cfo_id", "pl_item_id", "project_id"},
        check=_check_fixed_asset,
    ),
):
    register(router, resource)
