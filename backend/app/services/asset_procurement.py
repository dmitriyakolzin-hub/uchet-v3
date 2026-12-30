"""Маршрут CEO → подбор → CEO → CFO → юридическая служба → заказ."""
import datetime as dt

from sqlalchemy import func, or_, select

from app.core.permissions import Perm, Role
from app.models import (AssetReceipt, AssetRequest, Contract, Counterparty, Currency, Employee, Executor,
                        LegalEntity, Membership, PaymentRequest, User)
from app.models.asset import AssetRequestOffer
from app.services import asset_requests as assets, asset_route, leasing

STAGES = {
    "draft": "Черновик", "ceo_review": "Решение CEO", "waiting": "Ожидание",
    "selection": "Подбор и мониторинг", "offer_review": "Утверждение варианта CEO",
    "financing": "Источники финансирования и договоры", "legal_review": "Согласование договора — ЦФУ 2.5",
    "ordered": "Заказано", "shipped": "Отгружено", "delivered": "Доставлено", "received": "Принято",
    "trash": "Корзина", "rejected": "Отказ",
}
ACTIVE = ("ceo_review", "selection", "offer_review", "financing", "legal_review")
CONTRACT_STAGES = ("financing", "legal_review")
RAW = {"draft": "draft", "waiting": "revision", "trash": "cancelled", "rejected": "rejected",
       "ordered": "ordered", "shipped": "shipped", "delivered": "delivered", "received": "received"}


class WorkflowError(ValueError):
    pass


def legal_staff(db, user, org_id):
    if user.is_admin:
        return True
    roots = list(db.scalars(select(Executor.id).where(Executor.organization_id == org_id, Executor.is_active,
        or_(Executor.code.in_(("2.5", "2.5.")), Executor.name.startswith("2.5. ")))))
    if not roots:
        return False
    ids = set(db.scalars(select(Executor.id).where(Executor.organization_id == org_id, Executor.is_active,
                    or_(Executor.id.in_(roots), Executor.parent_id.in_(roots)))))
    head = db.scalar(select(Membership.user_id).where(Membership.organization_id == org_id, Membership.user_id == user.id,
                          Membership.role == Role.EXECUTOR_HEAD, Membership.executor_id.in_(ids)))
    employee = db.scalar(select(Employee.id).where(Employee.organization_id == org_id, Employee.user_id == user.id,
                          Employee.is_active, Employee.executor_id.in_(ids)).limit(1))
    return head is not None or employee is not None


def permissions(scope, req):
    admin = scope.user.is_admin
    ceo = admin or (scope.workflow_role == Role.CEO)
    buyer = admin or req.procurement_employee_id in scope.procurement_own
    cfo = Perm.SUPERVISE in scope.perms
    stage = req.workflow_stage
    return {"admin": admin, "ceo": ceo, "buyer": buyer, "cfo": cfo, "legal": scope.workflow_legal,
            "can_act": (stage in ("ceo_review", "offer_review", "waiting", "trash", "rejected") and ceo)
                or (stage == "selection" and buyer) or (stage == "financing" and cfo)
                or (stage == "legal_review" and scope.workflow_legal)}


def need(scope, req, who, *stages):
    if not req.workflow_stage or req.workflow_stage not in stages:
        raise WorkflowError("Действие недоступно на текущем этапе заявки")
    if not permissions(scope, req)[who]:
        raise PermissionError("Недостаточно прав для этого этапа заявки")


def move(db, req, user, stage, comment=""):
    previous = req.workflow_stage
    req.workflow_stage, req.status = stage, RAW.get(stage, "pending")
    req.reject_reason = comment if stage in ("waiting", "trash", "rejected") else ""
    assets.event(db, req, user, "workflow", f"{STAGES.get(previous, previous)} → {STAGES[stage]}"
                 + (f": {comment}" if comment else ""))


def start(db, req, scope):
    if req.workflow_stage != "draft" or not scope.can_edit(req):
        raise WorkflowError("Подать можно свой черновик заявки")
    assets.validate(db, req)
    if req.cost_kind:
        asset_route.check_cost(db, req)
    if req.needed_on:
        asset_route.recompute(db, req)
    move(db, req, scope.user, "ceo_review")


def ceo_decision(db, req, scope, decision, employee_id, comment):
    need(scope, req, "ceo", "ceo_review", "waiting", "trash", "rejected")
    if decision == "selection":
        person = assets._own(db, req, Employee, employee_id or req.procurement_employee_id, "Ответственный за закупку")
        if person is None or not person.is_active:
            raise WorkflowError("Назначьте действующего сотрудника ответственным за закупку")
        req.procurement_employee_id = person.id
        req.selected_offer_id = req.offer_approved_by = req.offer_approved_at = None
        move(db, req, scope.user, "selection", comment)
        assets.event(db, req, scope.user, "buyer_assigned", person.full_name)
    elif decision in ("waiting", "trash", "rejected"):
        if not comment.strip():
            raise WorkflowError("Укажите причину решения")
        if decision == "waiting" and req.workflow_stage != "waiting":
            req.resume_stage = req.workflow_stage if req.workflow_stage in ACTIVE else "ceo_review"
        move(db, req, scope.user, decision, comment)
    elif decision == "resume":
        move(db, req, scope.user, req.resume_stage if req.resume_stage in ACTIVE else "ceo_review", comment)
    else:
        raise WorkflowError("Неизвестное решение CEO")


def offer(db, req, offer_id):
    if offer_id is None:
        raise WorkflowError("Выберите вариант закупки")
    item = db.get(AssetRequestOffer, offer_id)
    if item is None or item.request_id != req.id:
        raise WorkflowError("Вариант не найден в этой заявке")
    return item


def add_offer(db, req, scope, data):
    need(scope, req, "buyer", "selection")
    supplier = assets._own(db, req, Counterparty, data.get("counterparty_id"), "Поставщик")
    if supplier:
        data["supplier_name"] = supplier.name
    item = AssetRequestOffer(request_id=req.id, created_by=scope.user.id, **data)
    db.add(item)
    db.flush()
    assets.event(db, req, scope.user, "offer_added", f"Вариант № {item.id}: {item.supplier_name}, {item.unit_price} ₽ за ед.")
    return item


def submit_offers(db, req, scope):
    need(scope, req, "buyer", "selection")
    if db.scalar(select(AssetRequestOffer.id).where(AssetRequestOffer.request_id == req.id,
                   AssetRequestOffer.rejected.is_(False)).limit(1)) is None:
        raise WorkflowError("Добавьте хотя бы один вариант закупки")
    move(db, req, scope.user, "offer_review")


def review_offer(db, req, scope, decision, offer_id, comment):
    need(scope, req, "ceo", "offer_review")
    if decision == "approve":
        item = offer(db, req, offer_id)
        if item.rejected:
            raise WorkflowError("Этот вариант уже отклонён — выберите другой")
        req.selected_offer_id = item.id
        req.offer_approved_by, req.offer_approved_at = scope.user.id, dt.datetime.now(dt.UTC)
        move(db, req, scope.user, "financing", f"Утверждён вариант № {item.id}. {comment}")
    elif decision == "selection":
        if not comment.strip():
            raise WorkflowError("Укажите, что нужно доработать")
        if offer_id is not None:
            offer(db, req, offer_id).rejected = True
        req.selected_offer_id = req.offer_approved_by = req.offer_approved_at = None
        move(db, req, scope.user, "selection", comment)
    elif decision in ("waiting", "rejected", "trash"):
        if not comment.strip():
            raise WorkflowError("Укажите причину решения")
        req.resume_stage = "offer_review"
        move(db, req, scope.user, decision, comment)


def hold(db, req, scope, decision, comment):
    who = "cfo" if req.workflow_stage == "financing" else "legal"
    need(scope, req, who, "financing", "legal_review")
    if not comment.strip():
        raise WorkflowError("Укажите причину решения")
    req.resume_stage = req.workflow_stage
    move(db, req, scope.user, decision, comment)


def finance(db, req, scope, data):
    need(scope, req, "cfo", "financing")
    previous_contract = req.contract_id
    contract_id = data.get("contract_id", req.contract_id)
    data["contract_id"] = contract_id
    contract = db.get(Contract, contract_id) if contract_id else None
    if contract_id and (not contract or contract.organization_id != req.organization_id
                        or (not contract.is_active and contract_id != previous_contract)):
        raise WorkflowError("Выберите действующий договор своей организации")
    data.setdefault("project_id", req.project_id)
    previous_project = req.project_id
    payment_plan = data.pop("payment_plan", None)
    if payment_plan:
        data["pay_date"] = min(x["pay_date"] for x in payment_plan)
    if not data["funding_source"].strip():
        raise WorkflowError("Укажите источник финансирования")
    selected = offer(db, req, req.selected_offer_id) if req.selected_offer_id else None
    if selected is None and not req.workflow_migrated:
        raise WorkflowError("Сначала CEO должен утвердить вариант закупки")
    if selected:
        data.update(model_name=selected.model_name, price=selected.unit_price)
        if selected.counterparty_id is not None and data["purchase_kind"] != "leasing":
            data["counterparty_id"] = selected.counterparty_id
    lease = data["purchase_kind"] == "leasing"
    shared = lease and contract and contract.lease_monthly is not None
    if contract and contract_id != previous_contract and contract.kind != ("leasing" if lease else "supplier"):
        raise WorkflowError("Выберите договор соответствующего вида")
    if shared:
        if not data.get("price") and not req.lease_basis_price:
            raise WorkflowError("Для распределения лизинга нужна стоимость позиции")
        # Условия договора не копируем целиком в каждую заявку. Доли появятся при согласовании.
        data.update(lease_months=contract.lease_months, pay_date=contract.lease_first_on,
                    lease_payment=req.lease_payment if req.periodic_id else None)
    if lease and not data.get("counterparty_id"):
        raise WorkflowError("Укажите лизингодателя")
    confirmed = data.pop("confirmed_lease_count", 0)
    if req.periodic_id is not None or assets.linked_payments(db, req):
        protected = ("price", "counterparty_id", "legal_entity_id", "contract_id", "purchase_kind",
                     "bank_account_id", "article_id", "project_id")
        if req.periodic_id is None:
            protected += ("pay_date", "lease_payment", "lease_months")
        if any(data.get(k) != getattr(req, k) for k in protected):
            if req.periodic_id is not None:
                raise WorkflowError("У лизинга с графиком нельзя заменить стороны, вид закупки, цену, счёт, статью или проект")
            raise WorkflowError("По прежнему решению уже есть платежи: условия закупки менять нельзя")
    if req.periodic_id is not None and not shared:
        leasing.revise_lease(db, req, scope.user, lease_payment=data["lease_payment"],
                             lease_months=data["lease_months"], pay_date=data["pay_date"],
                             confirmed_lease_count=confirmed)
    for key, value in data.items():
        setattr(req, key, value)
    if req.project_id is not None and req.cost_kind != "invest":
        req.cost_kind, req.budget_article_id = "invest", None
    assets.validate_decision(db, req)
    if contract_id != previous_contract:
        assets.event(db, req, scope.user, "contract",
                     f"CFO выбрал договор № {contract.number}" if contract else "CFO снял выбор договора")
    if req.cost_kind:
        asset_route.check_cost(db, req)
    if req.needed_on:
        asset_route.recompute(db, req)
    if req.project_id != previous_project:
        assets.event(db, req, scope.user, "project", "Изменён инвестпроект / подпроект при выборе финансирования")
    from app.services import asset_payment_plan
    asset_payment_plan.save(db, req, payment_plan, scope.user)
    req.financing_by, req.financing_at = scope.user.id, dt.datetime.now(dt.UTC)
    req.legal_approved_by = req.legal_approved_at = None
    move(db, req, scope.user, "legal_review", req.funding_source)


def legal_contract(db, req, scope, contract_id):
    need(scope, req, "legal", "legal_review")
    if contract_id != req.contract_id and (req.periodic_id is not None or assets.linked_payments(db, req)):
        raise WorkflowError("По прежнему договору уже есть график или платежи. Менять договор нельзя")
    previous = req.contract_id
    if contract_id and contract_id != previous:
        contract = db.get(Contract, contract_id)
        if not contract or not contract.is_active or contract.organization_id != req.organization_id:
            raise WorkflowError("Выберите действующий договор своей организации")
    with db.no_autoflush:
        req.contract_id = contract_id
        assets.validate_decision(db, req)
    if previous != contract_id:
        contract = db.get(Contract, contract_id) if contract_id else None
        assets.event(db, req, scope.user, "contract", f"Договор № {contract.number}" if contract else "Связь с договором снята")


def can_group_contracts(scope):
    return Perm.SUPERVISE in scope.perms or scope.workflow_legal


def selected_suppliers(db, rows):
    ids = [r.id for r in rows if r.selected_offer_id]
    if not ids:
        return {}
    return dict(db.execute(select(AssetRequest.id, AssetRequestOffer.counterparty_id)
        .join(AssetRequestOffer, AssetRequest.selected_offer_id == AssetRequestOffer.id)
        .where(AssetRequest.id.in_(ids), AssetRequestOffer.request_id == AssetRequest.id)).all())


def _group_contract(db, rows, contract_id, data):
    org_id = rows[0].organization_id
    if contract_id is not None:
        contract = db.scalar(select(Contract).where(
            Contract.organization_id == org_id, Contract.id == contract_id, Contract.is_active,
            Contract.kind.in_(("supplier", "leasing"))).with_for_update())
        if contract is None:
            raise WorkflowError("Выберите действующий договор поставки или лизинга своей организации")
    else:
        projects = {r.project_id if r.cost_kind == "invest" else None for r in rows}
        contract = Contract(organization_id=org_id, project_id=projects.pop() if len(projects) == 1 else None, **data)
        if db.get(Currency, contract.currency_id) is None:
            raise WorkflowError("Валюта не найдена")
    if not db.scalar(select(LegalEntity.id).where(LegalEntity.id == contract.legal_entity_id,
                     LegalEntity.organization_id == org_id, LegalEntity.is_active)):
        raise WorkflowError("Выберите действующее юрлицо своей организации")
    # Сериализуем одновременное создание договоров с одним контрагентом.
    party = select(Counterparty.id).where(Counterparty.id == contract.counterparty_id,
        Counterparty.organization_id == org_id, Counterparty.is_active)
    if not db.scalar(party.with_for_update() if contract_id is None else party):
        raise WorkflowError("Выберите действующего контрагента своей организации")
    if contract_id is None:
        duplicate = select(Contract.id).where(Contract.organization_id == org_id,
            Contract.counterparty_id == contract.counterparty_id, Contract.legal_entity_id == contract.legal_entity_id,
            Contract.kind == contract.kind, func.lower(func.trim(Contract.number)) == func.lower(contract.number))
        if contract.contract_date:
            duplicate = duplicate.where(or_(Contract.contract_date == contract.contract_date,
                                            Contract.contract_date.is_(None)))
        if db.scalar(duplicate):
            raise WorkflowError("Договор с таким номером уже есть у этих сторон. Выберите его из списка")
        db.add(contract)
        db.flush()
    return contract


def bulk_contract(db, rows, scope, contract_id, data, replacements):
    """Привязка не заменяет решение CFO и юридическое согласование."""
    for req in rows:
        if req.workflow_stage not in CONTRACT_STAGES:
            raise WorkflowError(f"Заявка № {req.number} должна быть на финансировании или согласовании договора")
    contract = _group_contract(db, rows, contract_id, data)
    lease = contract.kind == "leasing"
    suppliers = {} if lease else selected_suppliers(db, rows)
    ids = [r.id for r in rows if r.contract_id != contract.id]
    # Графики защищены по periodic_id, остальные оплаты и приёмки проверяем сразу для всей группы.
    blocked = set(db.scalars(select(PaymentRequest.asset_request_id).where(PaymentRequest.asset_request_id.in_(ids))))
    blocked.update(db.scalars(select(AssetReceipt.request_id).where(AssetReceipt.request_id.in_(ids))))
    changed = 0
    for req in rows:
        try:
            if req.legal_entity_id not in (None, contract.legal_entity_id):
                raise WorkflowError("другое юрлицо покупателя")
            if req.purchase_kind and (req.purchase_kind == "leasing") != lease:
                raise WorkflowError("вид договора не соответствует варианту закупки")
            if req.counterparty_id not in (None, contract.counterparty_id):
                raise WorkflowError("другой лизингодатель" if lease else "другой поставщик")
            if not lease and req.selected_offer_id:
                if req.id not in suppliers:
                    raise WorkflowError("утверждённое предложение не найдено")
                if suppliers[req.id] not in (None, contract.counterparty_id):
                    raise WorkflowError("CEO утвердил предложение другого поставщика")
            previous = req.contract_id
            if previous == contract.id:
                continue
            if req.periodic_id or req.legal_approved_at or req.id in blocked:
                raise WorkflowError("уже есть согласование, график, оплаты или приёмки")
            if previous is not None and replacements.get(req.id) != previous:
                raise WorkflowError("уже указан другой договор. Обновите список и подтвердите замену")
            req.contract_id = contract.id
            if req.workflow_stage == "financing":
                req.legal_entity_id = contract.legal_entity_id
                req.counterparty_id = contract.counterparty_id
                if lease:
                    req.purchase_kind = "leasing"
            else:
                assets.validate_decision(db, req)
            note = f"Выбран общий договор № {contract.number}"
            if previous:
                note += f" взамен № {db.get(Contract, previous).number}"
            assets.event(db, req, scope.user, "contract", note)
            changed += 1
        except (WorkflowError, assets.AssetRequestError) as exc:
            raise WorkflowError(f"Заявка № {req.number}: {exc}. Изменения не сохранены") from None
    return contract, changed


def legal_approve(db, req, scope, comment):
    need(scope, req, "legal", "legal_review")
    assets.validate_decision(db, req)
    if not req.contract_id or not req.funding_source.strip():
        raise WorkflowError("Выберите договор; источник финансирования указывает CFO")
    shared = req.purchase_kind == "leasing" and db.get(Contract, req.contract_id).lease_monthly is not None
    if req.purchase_kind == "leasing" and not shared and not (req.lease_payment and req.lease_months and req.pay_date):
        raise WorkflowError("CFO должен указать платёж, срок и дату первого платежа лизинга. Сохраните договор и верните заявку CFO")
    if req.periodic_id is None and not assets.linked_payments(db, req):
        finance_actor = db.get(User, req.financing_by)
        if finance_actor is None:
            raise WorkflowError("Не найдено решение CFO об источнике финансирования")
        if req.purchase_kind == "leasing":
            req.status = "approved"
            try:
                leasing.set_lease(db, req, finance_actor, contract_id=req.contract_id, payment=req.lease_payment,
                    months=req.lease_months, first_payment=req.pay_date, bank_account_id=req.bank_account_id,
                    article_id=req.article_id)
            except leasing.LeasingError as exc:
                raise WorkflowError(str(exc)) from None
        else:
            assets.create_payments(db, req, finance_actor)
    req.legal_approved_by, req.legal_approved_at = scope.user.id, dt.datetime.now(dt.UTC)
    req.legal_comment = comment
    req.decided_by, req.decided_at = scope.user.id, req.legal_approved_at
    move(db, req, scope.user, "ordered", "Договор согласован юридической службой. " + comment)


def document_right(scope, req, kind):
    p = permissions(scope, req)
    return ((kind == "supply" and scope.can_receive(req))
            or (kind == "offer" and req.workflow_stage == "selection" and p["buyer"])
            or (kind in ("contract", "other") and
                ((req.workflow_stage == "financing" and p["cfo"])
                 or (req.workflow_stage == "legal_review" and p["legal"]))))


ROUTE_ORDER = ("draft", "ceo_review", "selection", "offer_review", "financing", "legal_review",
               "ordered", "shipped", "delivered", "received")


def return_targets(req):
    current = req.resume_stage if req.workflow_stage in ("waiting", "trash", "rejected") else req.workflow_stage
    return list(ROUTE_ORDER[:ROUTE_ORDER.index(current)]) if current in ROUTE_ORDER else []


def return_stage(db, req, scope, target, reason):
    if not scope.user.is_admin:
        raise PermissionError("Возвращать на предыдущие этапы может администратор")
    if target not in return_targets(req):
        raise WorkflowError("Выберите предыдущий этап заявки")
    if not reason.strip():
        raise WorkflowError("Укажите причину возврата")
    if assets.received_quantity(db, req):
        raise WorkflowError("По заявке есть приёмки: сначала отмените их, чтобы вернуть этап без изменения имущества")
    if target in ("selection", "offer_review") and not req.procurement_employee_id:
        raise WorkflowError("Сначала назначьте закупщика на этапе CEO")
    rank = ROUTE_ORDER.index(target)
    if rank <= ROUTE_ORDER.index("selection"):
        req.selected_offer_id = req.offer_approved_by = req.offer_approved_at = None
    elif target == "offer_review":
        req.offer_approved_by = req.offer_approved_at = None
    if rank <= ROUTE_ORDER.index("financing"):
        req.financing_by = req.financing_at = None
    if rank <= ROUTE_ORDER.index("legal_review"):
        req.legal_approved_by = req.legal_approved_at = None
        req.legal_comment = ""
        req.decided_by = req.decided_at = None
    if rank < ROUTE_ORDER.index("delivered"):
        req.delivered_on = None
    req.resume_stage = None
    move(db, req, scope.user, target, "Возврат администратором: " + reason)


def bulk_stage(db, req, scope, target, reason, on):
    if not (scope.user.is_admin or scope.workflow_role == Role.CEO):
        raise PermissionError("Массовая смена этапа доступна администратору и CEO")
    s = req.workflow_stage
    if s is None:
        raise WorkflowError("Для прежнего маршрута используйте индивидуальные действия")
    if s == target:
        return False
    if scope.user.is_admin and target in return_targets(req):
        return_stage(db, req, scope, target, reason)
    elif target == "ceo_review" and s == "draft":
        assets.validate(db, req)
        if req.cost_kind:
            asset_route.check_cost(db, req)
        if req.needed_on:
            asset_route.recompute(db, req)
        move(db, req, scope.user, target, reason)
    elif s in ("waiting", "trash", "rejected") and target == req.resume_stage:
        ceo_decision(db, req, scope, "resume", None, reason)
    elif target == "selection" and s in ("ceo_review", "waiting", "trash", "rejected"):
        ceo_decision(db, req, scope, "selection", req.procurement_employee_id, reason)
    elif s == "offer_review" and target == "selection":
        review_offer(db, req, scope, "selection", None, reason)
    elif s == "selection" and target == "offer_review":
        if db.scalar(select(AssetRequestOffer.id).where(AssetRequestOffer.request_id == req.id,
                AssetRequestOffer.rejected.is_(False)).limit(1)) is None:
            raise WorkflowError("Сначала закупщик должен добавить варианты")
        move(db, req, scope.user, target, reason)
    elif s == "offer_review" and target == "financing":
        choices = list(db.scalars(select(AssetRequestOffer).where(AssetRequestOffer.request_id == req.id,
                          AssetRequestOffer.rejected.is_(False))))
        chosen = next((o for o in choices if o.id == req.selected_offer_id), None)
        if chosen is None and len(choices) == 1:
            chosen = choices[0]
        if chosen is None:
            raise WorkflowError("Несколько вариантов: выберите предложение отдельно в заявке")
        review_offer(db, req, scope, "approve", chosen.id, reason)
    elif s == "financing" and target == "legal_review" and scope.user.is_admin:
        data = {k:getattr(req, k) for k in assets.DECISION_FIELDS}
        data.update(funding_source=req.funding_source, project_id=req.project_id)
        finance(db, req, scope, data)
    elif s == "legal_review" and target == "ordered" and scope.user.is_admin:
        legal_approve(db, req, scope, reason)
    elif s in ("ordered", "shipped") and target in ("shipped", "delivered"):
        assets.set_delivery(db, req, scope.user, target, on, None)
        req.workflow_stage = req.status
    elif target in ("waiting", "trash", "rejected") and s in ACTIVE:
        if not reason.strip():
            raise WorkflowError("Укажите причину решения")
        req.resume_stage = s
        move(db, req, scope.user, target, reason)
    else:
        raise WorkflowError("Этот переход требует индивидуального решения по текущему маршруту")
    assets.event(db, req, scope.user, "bulk_stage", "Массовая смена этапа")
    return True
