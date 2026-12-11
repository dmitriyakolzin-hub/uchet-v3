"""Общий выбор инвестпроекта, дерево и неосвоенная часть заявок."""

from decimal import Decimal

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session

from app.models import (
    AssetItem,
    AssetReceipt,
    AssetRequest,
    FixedAsset,
    InvestmentProject,
    Operation,
    PaymentRequest,
)

ZERO = Decimal("0.00")
RESERVING_STATUSES = ("pending", "approved", "ordered", "shipped", "delivered", "received")


def selected(db: Session, organization_id: int, project_id: int | None):
    if project_id is None:
        return None
    project = db.get(InvestmentProject, project_id)
    if project is None or project.organization_id != organization_id:
        raise ValueError("Инвестпроект не найден в этой организации")
    return project


def branch_ids(db: Session, project_id: int) -> set[int]:
    project = db.get(InvestmentProject, project_id)
    if project is None:
        return set()
    return {project_id, *db.scalars(select(InvestmentProject.id).where(
        InvestmentProject.organization_id == project.organization_id,
        InvestmentProject.parent_id == project_id,
    ))}


def project_name(projects, project) -> str:
    parent = next((p for p in projects if p.id == project.parent_id), None)
    return f"{parent.name} / {project.name}" if parent else project.name


def check(db: Session, project: InvestmentProject, creating: bool):
    parent = selected(db, project.organization_id, project.parent_id)
    children = list(db.scalars(select(InvestmentProject).where(
        InvestmentProject.parent_id == project.id))) if project.id else []
    if parent is not None:
        if parent.id == project.id or parent.parent_id is not None or children:
            raise ValueError("Разрешены два уровня: инвестпроект → подпроект")
        if not parent.is_active:
            raise ValueError("Нельзя добавить подпроект к архивному проекту")
        siblings = list(db.scalars(select(InvestmentProject).where(
            InvestmentProject.parent_id == parent.id, InvestmentProject.id != (project.id or 0))))
        allocated = project.limit_amount + sum((p.limit_amount for p in siblings), ZERO)
        if parent.limit_amount > 0 and allocated > parent.limit_amount:
            raise ValueError("Сумма бюджетов подпроектов превышает бюджет проекта")
    if project.limit_amount > 0 and sum((p.limit_amount for p in children), ZERO) > project.limit_amount:
        raise ValueError("Бюджет проекта меньше суммы бюджетов его подпроектов")
    if not project.is_active and any(p.is_active for p in children):
        raise ValueError("Сначала переведите в архив подпроекты")
    # Перенос меняет принадлежность уже совершённых вложений: после начала работы запрещён.
    if not creating and inspect(project).attrs.parent_id.history.has_changes() and (
        db.scalar(select(AssetRequest.id).where(AssetRequest.project_id == project.id).limit(1))
        or db.scalar(select(FixedAsset.id).where(FixedAsset.project_id == project.id).limit(1))
        or db.scalar(select(PaymentRequest.id).where(PaymentRequest.project_id == project.id).limit(1))
        or db.scalar(select(Operation.id).where(
            (Operation.project_id == project.id) | (Operation.plan_project_id == project.id)).limit(1))
    ):
        raise ValueError("У проекта уже есть документы или план — перенос в другой проект недоступен")


def reserved(db: Session, req: AssetRequest) -> Decimal:
    """Резерв сохраняется после приёмки и уменьшается только на проведённые вложения.

    Оплата не уменьшает резерв стоимости. Полностью принятая, но ещё не учтённая покупка
    продолжает занимать бюджет. Лизинг без постановки как ОС остаётся обязательством.
    """
    from app.services.asset_route import amount

    need = amount(req) or ZERO
    items = db.execute(select(FixedAsset.cost).join(AssetItem, AssetItem.fixed_asset_id == FixedAsset.id)
                       .join(AssetReceipt, AssetReceipt.id == AssetItem.receipt_id)
                       .join(Operation, Operation.id == AssetItem.accounting_operation_id)
                       .where(AssetReceipt.request_id == req.id, Operation.status == "posted",
                              AssetItem.accounting == "fixed_asset")).scalars()
    return max(ZERO, need - sum(items, ZERO))
