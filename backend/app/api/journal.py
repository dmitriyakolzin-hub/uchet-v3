"""Журнал операций (docs/TZ.md, раздел 9).

Права: просмотр — VIEW; черновики — DRAFT (без права POST — только свои); проведение,
возврат в черновик, аннулирование, восстановление — POST.
"""

import datetime as dt
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Query, status
from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import Session, object_session

from app.api.access import (
    branch_ids,
    cfo_scope,
    executor_scope,
    get_organization_any,
    get_organization_for,
    get_organization_viewer,
    org_permissions,
    own_only,
)
from app.api.deps import CurrentUser, DbSession
from app.core.permissions import Perm
from app.models import Account, Operation, OperationEvent, PayoutSheet, Posting, User
from app.models.journal import ANALYTIC_COLUMNS, analytic_column
from app.schemas.journal import (
    BulkEditIn,
    BulkEditOut,
    BulkEditResult,
    BulkIn,
    BulkOut,
    BulkResult,
    EventOut,
    OperationIn,
    OperationList,
    OperationOut,
    PostingOut,
)
from app.services import bulk_edit as bulk_edit_service
from app.services import journal
from app.services.journal import JournalError
from app.services.ledger import select_lines

router = APIRouter(prefix="/api", tags=["Журнал операций"])

ACTION_PERMS = {"post": Perm.POST, "unpost": Perm.POST, "cancel": Perm.POST, "restore": Perm.POST}


def operation_out(op: Operation) -> OperationOut:
    postings = []
    for p in op.postings:
        sides = {
            side: {
                kind: getattr(p, analytic_column(side, kind))
                for kind in ANALYTIC_COLUMNS
                if getattr(p, analytic_column(side, kind)) is not None
            }
            for side in ("debit", "credit")
        }
        postings.append(PostingOut(
            id=p.id, line_no=p.line_no, debit_account_id=p.debit_account_id,
            credit_account_id=p.credit_account_id, amount=p.amount, currency_id=p.currency_id,
            amount_rub=p.amount_rub, amount_rub_manual=p.amount_rub_manual, quantity=p.quantity,
            debit=sides["debit"], credit=sides["credit"],
        ))
    return OperationOut(
        id=op.id, organization_id=op.organization_id, legal_entity_id=op.legal_entity_id,
        number=op.number, op_date=op.op_date, is_opening=op.is_opening,
        article_id=op.article_id, project_id=op.project_id, description=op.description,
        status=op.status, total_rub=sum((p.amount_rub or Decimal(0) for p in op.postings), Decimal(0)),
        postings=postings, payout_sheet_id=op.payout_sheet_id,
        payout_sheet_number=object_session(op).get(PayoutSheet, op.payout_sheet_id).number if op.payout_sheet_id else None,
        created_by=op.created_by, created_at=op.created_at,
        updated_by=op.updated_by, updated_at=op.updated_at, posted_by=op.posted_by, posted_at=op.posted_at,
    )


def _unprocessable(message: str) -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=message)


def _forbidden(message: str = "Недостаточно прав") -> HTTPException:
    return HTTPException(status.HTTP_403_FORBIDDEN, detail=message)


# --- Ветка ЦФО руководителя ЦФО: видна операция, где есть ЦФО ветки; менять — если нет ЦФО вне ветки ---


def _operation_cfos(op: Operation) -> set[int]:
    return {c for p in op.postings for c in (p.dt_cfo_id, p.ct_cfo_id) if c is not None}


def _operation_executors(op: Operation) -> set[int]:
    return {x for p in op.postings for x in (p.dt_executor_id, p.ct_executor_id) if x is not None}


def _journal_viewer(db: Session, user: User, organization_id: int) -> None:
    """Список журнала: право просмотра, свои черновики (сотрудник) или руководитель ЦФУ (22.5)."""
    if executor_scope(db, user, organization_id) is not None:
        get_organization_viewer(db, user, organization_id)
    else:
        get_organization_any(db, user, organization_id, Perm.VIEW, Perm.DRAFT)


def _body_cfos(body: OperationIn) -> set[int]:
    return {c for p in body.postings for c in (p.debit.cfo, p.credit.cfo) if c is not None}


def _branch(db: Session, user: User, organization_id: int) -> set[int] | None:
    scope = cfo_scope(db, user, organization_id)
    return None if scope is None else branch_ids(db, scope)


def _check_branch(cfos: set[int], branch: set[int] | None) -> None:
    if branch is None:
        return
    if not cfos & branch:
        raise _forbidden("Укажите в проводках ЦФО из вашей ветки")
    if cfos - branch:
        raise _forbidden("В операции есть ЦФО вне вашей ветки")


def _get_operation(db: Session, user: User, operation_id: int, perm: Perm) -> Operation:
    op = db.get(Operation, operation_id)
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, detail="Операция не найдена")
    if op is None or op.budget_version_id is not None:  # плановые операции — только через бюджет
        raise not_found
    try:
        if perm == Perm.VIEW:  # сотрудник (22.2) — свои операции, руководитель ЦФУ (22.5) — своего ЦФУ
            _journal_viewer(db, user, op.organization_id)
        else:
            get_organization_for(db, user, op.organization_id, perm)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_404_NOT_FOUND:
            raise not_found from None
        raise
    if own_only(db, user, op.organization_id) and op.created_by != user.id:
        raise not_found
    executors = executor_scope(db, user, op.organization_id)
    if executors is not None and not _operation_executors(op) & executors:
        raise not_found
    branch = _branch(db, user, op.organization_id)
    if branch is not None:
        if not _operation_cfos(op) & branch:
            raise not_found
        if perm != Perm.VIEW:
            _check_branch(_operation_cfos(op), branch)
    return op


def _check_can_change_draft(db: Session, user: User, op: Operation) -> None:
    """Черновик меняет тот, у кого есть право проводить, или его автор (руководитель ЦФО)."""
    if op.status != "draft":
        raise _unprocessable("Изменять и удалять можно только черновик — сначала верните операцию в черновик")
    if Perm.POST not in org_permissions(db, user, op.organization_id) and op.created_by != user.id:
        raise _forbidden("Можно изменять только свои черновики")


def _post_if_requested(db: Session, op: Operation, user: User, post_now: bool) -> None:
    if not post_now:
        return
    if Perm.POST not in org_permissions(db, user, op.organization_id):
        raise _forbidden("Нет права проводить операции")
    journal.post(db, op, user)


# --- Список и карточка ---


FACETS = ("status", "legal_entity_id", "account_id", "counterparty_id", "article_id")


def _filtered(db: Session, user: User, organization_id: int, f: dict, skip: str | None = None):
    """Отбор операций журнала по фильтрам; skip — фильтр, который не применять (для списка его значений)."""
    query = select(Operation).where(Operation.organization_id == organization_id, Operation.budget_version_id.is_(None))
    if own_only(db, user, organization_id):  # сотрудник — только свои операции (22.2)
        query = query.where(Operation.created_by == user.id)
    executors = executor_scope(db, user, organization_id)
    if executors is not None:  # руководитель ЦФУ — операции с его ЦФУ в проводках (22.5)
        mine = select_lines(organization_id, statuses=("draft", "posted", "cancelled"),
                            executor_ids=sorted(executors)).subquery()
        query = query.where(Operation.id.in_(select(mine.c.operation_id)))
    scope = cfo_scope(db, user, organization_id)
    if scope is not None:
        in_branch = select_lines(organization_id, statuses=("draft", "posted", "cancelled"), cfo_branch=scope).subquery()
        query = query.where(Operation.id.in_(select(in_branch.c.operation_id)))
    if f["date_from"]:
        query = query.where(Operation.op_date >= f["date_from"])
    if f["date_to"]:
        query = query.where(Operation.op_date <= f["date_to"])
    if f["status"] and skip != "status":
        query = query.where(Operation.status.in_(f["status"]))
    if f["legal_entity_id"] and skip != "legal_entity_id":
        query = query.where(Operation.legal_entity_id.in_(f["legal_entity_id"]))
    if f["q"]:
        query = query.where(Operation.description.ilike(f"%{f['q']}%"))
    if f["opening"] is not None:
        query = query.where(Operation.is_opening == f["opening"])
    amount = f.get("amount")
    if amount:  # сумма операции в рублях — как в колонке «Сумма» (docs/TZ.md, раздел 40, «Детали 35.1»)
        totals = (select(Posting.operation_id, func.coalesce(func.sum(Posting.amount_rub), 0).label("total"))
                  .join(Operation, Operation.id == Posting.operation_id)
                  .where(Operation.organization_id == organization_id)
                  .group_by(Posting.operation_id).subquery())
        op, a, b = amount
        if op == "between" and a is not None and b is not None and a > b:
            a, b = b, a
        cond = {"eq": lambda: totals.c.total == a, "gt": lambda: totals.c.total > a, "lt": lambda: totals.c.total < a,
                "between": lambda: and_(*([totals.c.total >= a] if a is not None else []),
                                        *([totals.c.total <= b] if b is not None else []))}[op]()
        query = query.where(Operation.id.in_(select(totals.c.operation_id).where(cond)))
    article_id = f["article_id"] if skip != "article_id" else None
    if article_id:
        # статья в шапке или в аналитике проводок
        lines = select_lines(organization_id, statuses=("draft", "posted", "cancelled")).subquery()
        query = query.where(or_(
            Operation.article_id.in_(article_id),
            Operation.id.in_(select(lines.c.operation_id).where(
                or_(lines.c.cash_flow_item.in_(article_id), lines.c.pl_item.in_(article_id)))),
        ))
    account_id = f["account_id"] if skip != "account_id" else None
    counterparty_id = f["counterparty_id"] if skip != "counterparty_id" else None
    if account_id or counterparty_id:
        # тот же отбор проводок, что и в отчётах (правило 6)
        lines = select_lines(
            organization_id, statuses=("draft", "posted", "cancelled"), account_ids=account_id or None,
            analytics_in={"counterparty": counterparty_id} if counterparty_id else None,
        ).subquery()
        query = query.where(Operation.id.in_(select(lines.c.operation_id)))
    return query


def _filters(date_from, date_to, status_, legal_entity_id, account_id, counterparty_id, article_id, q, opening,
             amount_op=None, amount=None, amount_to=None) -> dict:
    money = None
    if amount_op == "between" and (amount is not None or amount_to is not None):
        money = ("between", amount, amount_to)
    elif amount_op in ("eq", "gt", "lt") and amount is not None:
        money = (amount_op, amount, None)
    return {"date_from": date_from, "date_to": date_to, "status": status_, "legal_entity_id": legal_entity_id,
            "account_id": account_id, "counterparty_id": counterparty_id, "article_id": article_id, "q": q,
            "opening": opening, "amount": money}


AmountOpQ = Annotated[Literal["eq", "gt", "lt", "between"] | None, Query()]
AmountQ = Annotated[Decimal | None, Query(max_digits=18, decimal_places=2)]


StatusQ = Annotated[list[str] | None, Query(alias="status")]
EntityQ = Annotated[list[int] | None, Query(max_length=200)]  # несколько значений — «или»
AccountQ = Annotated[list[int] | None, Query(max_length=200)]
CounterpartyQ = Annotated[list[int] | None, Query(max_length=500)]
ArticleQ = Annotated[list[int] | None, Query(max_length=500)]
SearchQ = Annotated[str | None, Query(max_length=200)]


@router.get("/organizations/{organization_id}/operations", response_model=OperationList)
def list_operations(
    organization_id: int,
    user: CurrentUser,
    db: DbSession,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    status_: StatusQ = None,
    legal_entity_id: EntityQ = None,
    account_id: AccountQ = None,
    counterparty_id: CounterpartyQ = None,
    article_id: ArticleQ = None,
    q: SearchQ = None,
    opening: bool | None = None,  # true — только ввод остатков, false — без него, не указано — все
    amount_op: AmountOpQ = None,  # сумма: равно / больше / меньше / диапазон
    amount: AmountQ = None,
    amount_to: AmountQ = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 200,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> OperationList:
    _journal_viewer(db, user, organization_id)
    query = _filtered(db, user, organization_id, _filters(date_from, date_to, status_, legal_entity_id, account_id,
                                                          counterparty_id, article_id, q, opening,
                                                          amount_op, amount, amount_to))
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    ops = db.scalars(query.order_by(Operation.op_date.desc(), Operation.number.desc()).limit(limit).offset(offset))
    return OperationList(items=[operation_out(op) for op in ops], total=total)


@router.get("/organizations/{organization_id}/operations/facets", response_model=dict[str, list])
def operation_facets(
    organization_id: int,
    user: CurrentUser,
    db: DbSession,
    date_from: dt.date | None = None,
    date_to: dt.date | None = None,
    status_: StatusQ = None,
    legal_entity_id: EntityQ = None,
    account_id: AccountQ = None,
    counterparty_id: CounterpartyQ = None,
    article_id: ArticleQ = None,
    q: SearchQ = None,
    opening: bool | None = None,
    amount_op: AmountOpQ = None,
    amount: AmountQ = None,
    amount_to: AmountQ = None,
) -> dict[str, list]:
    """Значения для фильтров журнала (docs/TZ.md, раздел 25): что есть у операций, отобранных остальными фильтрами
    (свой фильтр не применяется — в нём можно отметить ещё значения). Счета — вместе с их родителями."""
    _journal_viewer(db, user, organization_id)
    f = _filters(date_from, date_to, status_, legal_entity_id, account_id, counterparty_id, article_id, q, opening,
                 amount_op, amount, amount_to)
    result: dict[str, list] = {}
    for facet in FACETS:
        ids = _filtered(db, user, organization_id, f, skip=facet).with_only_columns(Operation.id).subquery()
        if facet == "status":
            values = db.scalars(select(Operation.status).where(Operation.id.in_(select(ids.c.id))).distinct())
        elif facet == "legal_entity_id":
            values = db.scalars(select(Operation.legal_entity_id).where(Operation.id.in_(select(ids.c.id))).distinct())
        elif facet == "account_id":
            found = set()
            for col in (Posting.debit_account_id, Posting.credit_account_id):
                found |= set(db.scalars(select(col).where(Posting.operation_id.in_(select(ids.c.id))).distinct()))
            parents = dict(db.execute(select(Account.id, Account.parent_id)).all())
            for account in list(found):
                while parents.get(account) is not None:
                    account = parents[account]
                    found.add(account)
            values = found
        elif facet == "counterparty_id":
            values = set()
            for side in ("debit", "credit"):
                col = getattr(Posting, analytic_column(side, "counterparty"))
                values |= set(db.scalars(select(col).where(Posting.operation_id.in_(select(ids.c.id))).distinct()))
        else:
            values = set(db.scalars(select(Operation.article_id).where(Operation.id.in_(select(ids.c.id))).distinct()))
            for side in ("debit", "credit"):
                for kind in ("cash_flow_item", "pl_item"):
                    col = getattr(Posting, analytic_column(side, kind))
                    values |= set(db.scalars(select(col).where(Posting.operation_id.in_(select(ids.c.id))).distinct()))
        result[facet] = sorted(v for v in values if v is not None)
    return result


@router.get("/operations/{operation_id}", response_model=OperationOut)
def get_operation(operation_id: int, user: CurrentUser, db: DbSession) -> OperationOut:
    return operation_out(_get_operation(db, user, operation_id, Perm.VIEW))


@router.get("/operations/{operation_id}/history", response_model=list[EventOut])
def operation_history(operation_id: int, user: CurrentUser, db: DbSession) -> list[EventOut]:
    _get_operation(db, user, operation_id, Perm.VIEW)
    rows = db.execute(
        select(OperationEvent, User)
        .join(User, User.id == OperationEvent.user_id)
        .where(OperationEvent.operation_id == operation_id)
        .order_by(OperationEvent.at, OperationEvent.id)
    )
    return [
        EventOut(action=e.action, at=e.at, user_id=u.id, user_name=u.full_name or u.login, details=e.details)
        for e, u in rows
    ]


# --- Создание, изменение, удаление ---


@router.post("/organizations/{organization_id}/operations", response_model=OperationOut, status_code=201)
def create_operation(
    organization_id: int, body: OperationIn, user: CurrentUser, db: DbSession, post: bool = False
) -> OperationOut:
    get_organization_for(db, user, organization_id, Perm.DRAFT)
    _check_branch(_body_cfos(body), _branch(db, user, organization_id))
    op = Operation(
        organization_id=organization_id, created_by=user.id, status="draft", is_opening=body.is_opening
    )
    try:
        journal.save_draft(db, op, body, user)
        op.number = journal.next_number(db, organization_id)
        db.add(op)
        db.flush()
        journal._event(db, op, user, "created")
        _post_if_requested(db, op, user, post)
    except JournalError as exc:
        db.rollback()
        raise _unprocessable(str(exc)) from None
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    db.expire_all()  # отдать значения так, как они записаны в базе (10.5 → 10.50)
    return operation_out(op)


@router.put("/operations/{operation_id}", response_model=OperationOut)
def update_operation(
    operation_id: int, body: OperationIn, user: CurrentUser, db: DbSession, post: bool = False
) -> OperationOut:
    op = _get_operation(db, user, operation_id, Perm.DRAFT)
    _check_can_change_draft(db, user, op)
    _check_branch(_body_cfos(body), _branch(db, user, op.organization_id))
    try:
        journal.save_draft(db, op, body, user)
        db.flush()
        journal._event(db, op, user, "updated")
        _post_if_requested(db, op, user, post)
    except JournalError as exc:
        db.rollback()
        raise _unprocessable(str(exc)) from None
    except HTTPException:
        db.rollback()
        raise
    db.commit()
    db.expire_all()  # отдать значения так, как они записаны в базе (10.5 → 10.50)
    return operation_out(op)


@router.delete("/operations/{operation_id}", status_code=204)
def delete_operation(operation_id: int, user: CurrentUser, db: DbSession) -> None:
    op = _get_operation(db, user, operation_id, Perm.DRAFT)
    _check_can_change_draft(db, user, op)
    db.delete(op)
    db.commit()


# --- Смена статуса: провести / вернуть в черновик / аннулировать / восстановить ---


def _make_action_route(action: str):
    def run_action(operation_id: int, user: CurrentUser, db: DbSession) -> OperationOut:
        op = _get_operation(db, user, operation_id, ACTION_PERMS[action])
        try:
            journal.TRANSITIONS[action](db, op, user)
        except JournalError as exc:
            db.rollback()
            raise _unprocessable(str(exc)) from None
        db.commit()
        db.expire_all()
        return operation_out(op)

    run_action.__name__ = f"{action}_operation"
    return run_action


for _action in ACTION_PERMS:
    router.add_api_route(
        f"/operations/{{operation_id}}/{_action}", _make_action_route(_action),
        methods=["POST"], response_model=OperationOut,
    )


# --- Массовые действия ---


@router.post("/organizations/{organization_id}/operations/bulk", response_model=BulkOut)
def bulk_action(organization_id: int, body: BulkIn, user: CurrentUser, db: DbSession) -> BulkOut:
    get_organization_any(db, user, organization_id, Perm.VIEW, Perm.DRAFT)
    perms = org_permissions(db, user, organization_id)
    branch = _branch(db, user, organization_id)
    own = own_only(db, user, organization_id)
    results = []
    for operation_id in dict.fromkeys(body.ids):  # без повторов, порядок сохраняется
        op = db.get(Operation, operation_id)
        if (op is None or op.organization_id != organization_id or op.budget_version_id is not None
                or (branch is not None and not _operation_cfos(op) & branch)
                or (own and op.created_by != user.id)):
            results.append(BulkResult(id=operation_id, ok=False, error="Операция не найдена"))
            continue
        try:
            if branch is not None:
                try:
                    _check_branch(_operation_cfos(op), branch)
                except HTTPException as exc:
                    raise JournalError(exc.detail) from None
            with db.begin_nested():  # ошибка в одной операции не отменяет остальные
                if body.action == "delete":
                    if Perm.DRAFT not in perms:
                        raise JournalError("Недостаточно прав")
                    if op.status != "draft":
                        raise JournalError("Удалить можно только черновик")
                    if Perm.POST not in perms and op.created_by != user.id:
                        raise JournalError("Можно удалять только свои черновики")
                    db.delete(op)
                else:
                    if ACTION_PERMS[body.action] not in perms:
                        raise JournalError("Недостаточно прав")
                    journal.TRANSITIONS[body.action](db, op, user)
                db.flush()
            results.append(BulkResult(id=operation_id, ok=True))
        except JournalError as exc:
            results.append(BulkResult(id=operation_id, ok=False, error=str(exc)))
    db.commit()
    done = sum(r.ok for r in results)
    return BulkOut(done=done, failed=len(results) - done, results=results)


# --- Массовое изменение: замены полей во всех выбранных операциях ---


@router.post("/organizations/{organization_id}/operations/bulk-edit", response_model=BulkEditOut)
def bulk_edit(organization_id: int, body: BulkEditIn, user: CurrentUser, db: DbSession) -> BulkEditOut:
    get_organization_for(db, user, organization_id, Perm.DRAFT)
    perms = org_permissions(db, user, organization_id)
    branch = _branch(db, user, organization_id)
    changes = []
    for c in body.changes:
        new, old = c.new, c.old
        if c.field == "op_date":
            try:
                new = dt.date.fromisoformat(str(new))
            except ValueError:
                raise _unprocessable("Новая дата — в виде ГГГГ-ММ-ДД") from None
        elif c.field != "description":
            if not isinstance(new, int) or (old is not None and not isinstance(old, int)):
                raise _unprocessable("Укажите значение из справочника")
        changes.append(bulk_edit_service.Change(field=c.field, new=new, side=c.side, old=old, mode=c.mode))

    ops, missing = [], []
    for operation_id in dict.fromkeys(body.ids):
        op = db.get(Operation, operation_id)
        if (op is None or op.organization_id != organization_id or op.budget_version_id is not None
                or (branch is not None and not _operation_cfos(op) & branch)):
            missing.append(operation_id)
        else:
            ops.append(op)

    def can_change_draft(op: Operation) -> None:
        if Perm.POST not in perms and op.created_by != user.id:
            raise JournalError("Можно изменять только свои черновики")

    def branch_check(op: Operation) -> None:
        try:
            _check_branch(_operation_cfos(op), branch)
        except HTTPException as exc:
            raise JournalError(exc.detail) from None

    try:
        results = bulk_edit_service.run(db, user, organization_id, ops, changes, can_post=Perm.POST in perms,
                                        can_change_draft=can_change_draft, branch_check=branch_check,
                                        dry_run=body.dry_run)
    except JournalError as exc:
        db.rollback()
        raise _unprocessable(str(exc)) from None
    if body.dry_run:
        db.rollback()
    else:
        db.commit()
    out = [BulkEditResult(id=r.id, number=r.number, ok=r.ok, changed=r.changed, error=r.error, details=r.details)
           for r in results]
    out += [BulkEditResult(id=i, number=None, ok=False, changed=False, error="Операция не найдена") for i in missing]
    return BulkEditOut(dry_run=body.dry_run, changed=sum(r.changed for r in out),
                       unchanged=sum(r.ok and not r.changed for r in out), failed=sum(not r.ok for r in out),
                       results=out)
