"""План бюджета (docs/TZ.md, раздел 13): ячейка сетки = одна плановая операция журнала.

Ячейка — версия + вид плана (pl — ОПиУ, cf — ДДС) + ЦФО + статья + месяц. Проводка ячейки строится
по шаблону статьи (Дт/Кт); ЦФО и статья ставятся в аналитику там, где её требует счёт. Плановые операции
отбираются той же select_lines(statuses=("plan",), budget_version_ids=...), что и факт.
"""

import datetime as dt
import io
from dataclasses import dataclass, field
from decimal import Decimal

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.money import round_money
from app.models import (
    Account,
    Article,
    Budget,
    PlanVolume,
    BudgetVersion,
    Cfo,
    Executor,
    InvestmentProject,
    LegalEntity,
    Operation,
    PlanChange,
    Posting,
    User,
)
from app.models.journal import ANALYTIC_COLUMNS, analytic_column
from app.schemas.journal import AnalyticsIn, OperationIn, PostingIn
from app.services import journal
from app.services import report_xlsx as xlsx
from app.services.articles import labels as article_labels
from app.services.articles import system_article
from app.services.excel_import import (
    ArticleLookup,
    Column,
    RowError,
    RowProblem,
    _decimal,
    _read_rows,
    _text,
    cfo_lookup,
    executor_lookup,
)

MONTH_TITLES = ["Январь", "Февраль", "Март", "Апрель", "Май", "Июнь", "Июль", "Август", "Сентябрь", "Октябрь",
                "Ноябрь", "Декабрь"]
PL_ORDER = ["revenue", "internal", "cost", "selling", "admin", "other_income", "other_expense", "income_tax"]
PL_GROUPS = {"revenue": "Выручка", "internal": "Внутренние обороты", "cost": "Себестоимость продаж", "selling": "Коммерческие расходы",
             "admin": "Управленческие расходы", "other_income": "Прочие доходы", "other_expense": "Прочие расходы",
             "income_tax": "Налог на прибыль"}
CF_GROUPS = {("operating", "inflow"): "Операционная: поступления", ("operating", "outflow"): "Операционная: выплаты",
             ("investing", "inflow"): "Инвестиционная: поступления", ("investing", "outflow"): "Инвестиционная: выплаты",
             ("financing", "inflow"): "Финансовая: поступления", ("financing", "outflow"): "Финансовая: выплаты"}


PROJECT_STATUSES = {"planned": "план", "active": "в работе", "done": "завершён"}


class PlanError(ValueError):
    """Ячейку плана нельзя записать; текст — для пользователя."""


@dataclass
class Cell:
    article_id: int
    month: int
    amount: Decimal | None  # None или 0 — очистить ячейку


def month_key(year: int, month: int) -> str:
    return f"{year}-{month:02d}"


def _named(article: Article, names: dict[int, str]) -> Article:
    article.display_name = names.get(article.id, article.name)
    return article


def _label_key(article: Article) -> tuple:
    """Статьи с кодом — по коду (2.6.9 раньше 2.6.10), без кода — после них по подписи."""
    code = tuple(int(p) for p in (article.code or "").strip(".").split(".") if p.isdigit())
    return (0, code, "") if article.code else (1, (), article.display_name.lower())


def plan_articles(db: Session, organization_id: int, kind: str) -> list[tuple[Article, str]]:
    """Статьи сетки (без подстатей, с шаблоном проводки) и их группа, в порядке отчёта.
    У каждой статьи заполняется display_name — подпись «код путь» (articles.labels)."""
    names = article_labels(db, organization_id)
    query = select(Article).where(Article.organization_id == organization_id, Article.is_active,
                                  Article.debit_account_id.is_not(None),
                                  Article.id.not_in(select(Article.parent_id).where(Article.parent_id.is_not(None))))
    if kind == "inv":
        # статьи вложений: ДДС «инвестиционная, выплаты» с шаблоном Дт 08
        investment = select(Account.id).where(Account.code.like("08%"))
        items = db.scalars(query.where(Article.is_cash_flow, Article.cash_flow_activity == "investing",
                                       Article.cash_flow_direction == "outflow",
                                       Article.debit_account_id.in_(investment)))
        return sorted(((_named(a, names), "") for a in items), key=lambda x: _label_key(x[0]))
    if kind == "pl":
        items = [(_named(a, names), PL_GROUPS[a.pl_section]) for a in db.scalars(query.where(Article.is_pl))]
        order = {s: i for i, s in enumerate(PL_ORDER)}
        return sorted(items, key=lambda x: (order[x[0].pl_section], _label_key(x[0])))
    items = [(_named(a, names), CF_GROUPS[(a.cash_flow_activity, a.cash_flow_direction)])
             for a in db.scalars(query.where(Article.is_cash_flow, ~Article.is_transfer))]
    keys = list(CF_GROUPS)
    return sorted(items, key=lambda x: (keys.index((x[0].cash_flow_activity, x[0].cash_flow_direction)),
                                        _label_key(x[0])))


def _legal_entity(db: Session, organization_id: int, cfo: Cfo | None) -> int:
    """Юрлицо плановой операции: юрлицо «Компании» в ветке ЦФО, иначе первое юрлицо организации."""
    if cfo is not None:
        ids = [int(i) for i in str(cfo.path).split(".")]
        for node in db.scalars(select(Cfo).where(Cfo.id.in_(ids))):
            if node.legal_entity_id:
                return node.legal_entity_id
    entity_id = db.scalar(select(LegalEntity.id).where(LegalEntity.organization_id == organization_id,
                                                       LegalEntity.is_active).order_by(LegalEntity.id).limit(1))
    if entity_id is None:
        raise PlanError("В организации нет юрлица — добавьте его в «Организации»")
    return entity_id


def _posting(db: Session, kind: str, article: Article, cfo_id: int | None, amount: Decimal,
             executor_id: int | None = None) -> PostingIn:
    sides = {}
    for side, account_id in (("debit", article.debit_account_id), ("credit", article.credit_account_id)):
        required = {a.kind for a in db.get(Account, account_id).analytics}
        analytics = AnalyticsIn()
        # внутренние обороты (бюджет ЦФО): план — только на своей стороне, иначе выручка и закупка ЦФО гасятся
        own_side = side == ("debit" if article.system_key == "internal_purchase" else "credit")
        if "cfo" in required and cfo_id is not None and (article.pl_section != "internal" or own_side):
            analytics.cfo = cfo_id
            analytics.executor = executor_id  # ЦФУ — там же, где ЦФО
        if "pl_item" in required and article.is_pl and (article.pl_section != "internal" or own_side):
            analytics.pl_item = article.id
        if "cash_flow_item" in required and article.is_cash_flow:
            analytics.cash_flow_item = article.id
        sides[side] = analytics
    return PostingIn(debit_account_id=article.debit_account_id, credit_account_id=article.credit_account_id,
                     amount=amount, debit=sides["debit"], credit=sides["credit"])


def cell_list(db: Session, version: BudgetVersion, kind: str, article_ids: list[int], months: list[int], *,
              cfo_ids: set[int] | None = None, executor_ids: set[int] | None = None,
              legal_entity_id: int | None = None) -> list[dict]:
    """Плановые операции версии по статьям и месяцам (для окна «Плановые операции» из отчётов).
    cfo_ids / executor_ids / legal_entity_id — те же ограничения, что у отчёта, чтобы итог совпал с его цифрой."""
    budget = db.get(Budget, version.budget_id)
    days = [dt.date(budget.year, m, 1) for m in months if m in budget.months]
    query = select(Operation).where(Operation.budget_version_id == version.id, Operation.plan_kind == kind,
                                    Operation.article_id.in_(article_ids), Operation.op_date.in_(days))
    if cfo_ids is not None:
        query = query.where(Operation.plan_cfo_id.in_(cfo_ids))
    if executor_ids is not None:
        query = query.where(Operation.plan_executor_id.in_(executor_ids))
    if legal_entity_id is not None:
        query = query.where(Operation.legal_entity_id == legal_entity_id)
    return [{"operation_id": op.id, "cfo_id": op.plan_cfo_id, "executor_id": op.plan_executor_id,
             "project_id": op.plan_project_id, "article_id": op.article_id, "month": op.op_date.month,
             "auto": op.plan_auto or op.plan_debt_id is not None, "debt_id": op.plan_debt_id,
             "amount": sum((p.amount or Decimal(0) for p in op.postings), Decimal("0.00"))}
            for op in db.scalars(query.order_by(Operation.op_date, Operation.plan_cfo_id, Operation.id))]


def _cell_op(db: Session, version_id: int, kind: str, cfo_id: int | None, article_id: int, op_date: dt.date,
             executor_id: int | None = None, project_id: int | None = None, auto: bool = False):
    """Ячейка: ручная (auto=False) или посчитанная из плана объёмов (auto=True) — они хранятся рядом."""
    query = select(Operation).where(Operation.budget_version_id == version_id, Operation.plan_kind == kind,
                                    Operation.article_id == article_id, Operation.op_date == op_date,
                                    _project_is(project_id), Operation.plan_auto.is_(auto),
                                    Operation.plan_debt_id.is_(None))  # ячейки графиков кредитов — свои
    query = query.where(Operation.plan_cfo_id.is_(None) if cfo_id is None else Operation.plan_cfo_id == cfo_id)
    query = query.where(Operation.plan_executor_id.is_(None) if executor_id is None
                        else Operation.plan_executor_id == executor_id)
    return db.scalar(query)


def _project_is(project_id: int | None):
    return Operation.plan_project_id.is_(None) if project_id is None else Operation.plan_project_id == project_id


def _shift(day: dt.date, months: int) -> dt.date:
    index = day.year * 12 + day.month - 1 + months
    return dt.date(index // 12, index % 12 + 1, 1)


def rebuild_payments(db: Session, version: BudgetVersion, project: InvestmentProject, user: User) -> None:
    """Плановые оплаты проекта в плане ДДС: сумма вложений месяца → оплата месяцем позже на сдвиг оплаты."""
    for op in db.scalars(select(Operation).where(Operation.budget_version_id == version.id,
                                                 Operation.plan_kind == "cf", Operation.plan_project_id == project.id)):
        db.delete(op)
    db.flush()
    totals: dict[dt.date, Decimal] = {}
    for op in db.scalars(select(Operation).where(Operation.budget_version_id == version.id,
                                                 Operation.plan_kind == "inv", Operation.plan_project_id == project.id)):
        day = _shift(op.op_date, project.payment_lag_months)
        totals[day] = totals.get(day, Decimal("0.00")) + sum((p.amount or Decimal(0) for p in op.postings), Decimal(0))
    if not totals:
        return
    article = system_article(db, project.organization_id, "asset_purchase")
    if article is None or article.debit_account_id is None:
        raise PlanError("Нет системной статьи покупки ОС с шаблоном — восстановите её в справочнике статей")
    entity_id = _legal_entity(db, project.organization_id, db.get(Cfo, project.cfo_id))
    for day, amount in sorted(totals.items()):
        op = Operation(organization_id=project.organization_id, number=0, status="plan", created_by=user.id,
                       budget_version_id=version.id, plan_kind="cf", plan_project_id=project.id)
        body = OperationIn(legal_entity_id=entity_id, op_date=day, article_id=article.id,
                           description=f"План оплаты: {project.name}", postings=[_posting(db, "cf", article, None, amount)])
        journal.save_draft(db, op, body, user)
        db.add(op)
    db.flush()


def refresh_project(db: Session, project: InvestmentProject) -> None:
    """Изменились ЦФО, ЦФУ или сдвиг оплаты проекта — поправить план в черновиках версий."""
    versions = set()
    for op in db.scalars(select(Operation).join(BudgetVersion, BudgetVersion.id == Operation.budget_version_id).where(
            Operation.plan_project_id == project.id, Operation.plan_kind == "inv", BudgetVersion.status == "draft")):
        op.plan_cfo_id, op.plan_executor_id = project.cfo_id, project.executor_id
        versions.add(op.budget_version_id)
    for version_id in versions:
        creator = db.get(User, db.scalar(select(Operation.created_by).where(Operation.budget_version_id == version_id).limit(1)))
        rebuild_payments(db, db.get(BudgetVersion, version_id), project, creator)


def set_cells(db: Session, version: BudgetVersion, kind: str, cfo_id: int | None, cells: list[Cell], user: User,
              executor_id: int | None = None, project_id: int | None = None, guard=None, auto: bool = False) -> int:
    """Записать ячейки сетки (строка: статья + ЦФУ, если указан); возвращает число изменённых ячеек.
    guard(cfo_id) — проверка прав пользователя (plan_access.Guard): бросает PlanError, если менять нельзя,
    и возвращает True, если правка идёт после утверждения — тогда каждая ячейка пишется в историю.
    Без guard — только черновик версии (программные вызовы)."""
    if guard is None and version.status != "draft":
        raise PlanError("Менять можно только черновик версии; для пересмотра создайте новую версию")
    budget = db.get(Budget, version.budget_id)
    cfo = None
    if cfo_id is not None:
        cfo = db.get(Cfo, cfo_id)
        if cfo is None or cfo.organization_id != budget.organization_id:
            raise PlanError("ЦФО не найден в этой организации")
    project = None
    if kind == "inv":
        project = db.get(InvestmentProject, project_id) if project_id is not None else None
        if project is None or project.organization_id != budget.organization_id:
            raise PlanError("Выберите инвестпроект этой организации")
        cfo, cfo_id, executor_id = db.get(Cfo, project.cfo_id), project.cfo_id, project.executor_id
    elif project_id is not None:
        raise PlanError("Инвестпроект указывается только в плане инвестиций")
    if kind == "pl" and cfo is None:
        raise PlanError("План ОПиУ вводится по ЦФО — выберите ЦФО")
    if executor_id is not None:
        executor = db.get(Executor, executor_id)
        if executor is None or executor.organization_id != budget.organization_id:
            raise PlanError("ЦФУ не найден в этой организации")
        if kind == "cf":
            raise PlanError("ЦФУ не указывается в плане ДДС")
    audit = guard(cfo_id) if guard is not None else False
    allowed = {a.id: a for a, _ in plan_articles(db, budget.organization_id, kind)}
    entity_id = None
    changed = 0
    for cell in cells:
        article = allowed.get(cell.article_id)
        if article is None:
            raise PlanError("Статья не подходит для этого плана (нужен шаблон проводки и признак ДДС / ОПиУ)")
        if cell.month not in budget.months:
            raise PlanError(f"Месяц {cell.month} не входит в период бюджета «{budget.title}»")
        amount = round_money(cell.amount) if cell.amount is not None else None
        if amount is not None and amount < 0:
            raise PlanError(f"«{article.name}»: сумма плана не может быть отрицательной")
        op_date = dt.date(budget.year, cell.month, 1)
        op = _cell_op(db, version.id, kind, cfo_id, article.id, op_date, executor_id, project_id, auto)
        if audit:
            old_amount = sum((p.amount or Decimal(0) for p in op.postings), Decimal("0.00")) if op is not None else None
            if (old_amount or None) != (amount or None):
                db.add(PlanChange(version_id=version.id, kind=kind, cfo_id=cfo_id, executor_id=executor_id,
                                  article_id=article.id, month=cell.month, old_amount=old_amount,
                                  new_amount=amount or None, user_id=user.id))
        if not amount:
            if op is not None:
                db.delete(op)
                changed += 1
            continue
        if entity_id is None:
            entity_id = _legal_entity(db, budget.organization_id, cfo)
        if op is None:
            op = Operation(organization_id=budget.organization_id, number=0, status="plan", created_by=user.id,
                           budget_version_id=version.id, plan_kind=kind, plan_cfo_id=cfo_id,
                           plan_executor_id=executor_id, plan_project_id=project_id, plan_auto=auto)
        body = OperationIn(legal_entity_id=entity_id, op_date=op_date, article_id=article.id,
                           description=f"План: {article.name}" + (f" — {project.name}" if project else "")
                           + (" (из плана объёмов)" if auto else ""),
                           postings=[_posting(db, kind, article, cfo_id, amount, executor_id)])
        journal.save_draft(db, op, body, user)
        db.add(op)
        changed += 1
    db.flush()
    if project is not None:
        rebuild_payments(db, version, project, user)
    return changed


def executor_labels(db: Session, organization_id: int) -> dict[int, str]:
    """ЦФУ → «Отдел / Исполнитель»."""
    items = list(db.scalars(select(Executor).where(Executor.organization_id == organization_id)))
    names = {e.id: e.name for e in items}
    return {e.id: f"{names[e.parent_id]} / {e.name}" if e.parent_id else e.name for e in items}


def _months(budget: Budget) -> list[dict]:
    return [{"key": month_key(budget.year, m), "month": m, "title": MONTH_TITLES[m - 1]} for m in budget.months]


def grid(db: Session, version: BudgetVersion, kind: str, cfo_id: int | None) -> dict:
    """Ячейки ЦФО: по строке на статью и ещё по строке на каждый ЦФУ, у которого есть план по статье."""
    budget = db.get(Budget, version.budget_id)
    query = select(Operation).where(Operation.budget_version_id == version.id, Operation.plan_kind == kind)
    query = query.where(Operation.plan_cfo_id.is_(None) if cfo_id is None else Operation.plan_cfo_id == cfo_id,
                        Operation.plan_project_id.is_(None))  # оплаты инвестпроектов — в плане инвестиций
    values: dict[tuple[int, int | None], dict[str, Decimal]] = {}
    auto: dict[int, dict[str, Decimal]] = {}  # посчитано из плана объёмов — отдельной строкой, только просмотр
    debt: dict[int, dict[str, Decimal]] = {}  # из графиков кредитов и лизинга — отдельной строкой, только просмотр
    for op in db.scalars(query):
        amount = sum((p.amount or Decimal(0) for p in op.postings), Decimal("0.00"))
        key = month_key(op.op_date.year, op.op_date.month)
        if op.plan_debt_id is not None:
            row = debt.setdefault(op.article_id, {})
            row[key] = row.get(key, Decimal("0.00")) + amount
            continue
        if op.plan_auto:
            auto.setdefault(op.article_id, {})[key] = amount
            continue
        values.setdefault((op.article_id, op.plan_executor_id), {})[key] = amount
    labels = executor_labels(db, budget.organization_id) if any(e for _, e in values) else {}
    rows = []
    for a, group in plan_articles(db, budget.organization_id, kind):
        rows.append({"article_id": a.id, "executor_id": None, "executor_name": "", "name": a.display_name, "group": group,
                     "values": values.get((a.id, None), {})})
        if a.id in auto:
            rows.append({"article_id": a.id, "executor_id": None, "executor_name": "", "auto": True,
                         "name": f"{a.display_name} (из объёмов)", "group": group, "values": auto[a.id]})
        if a.id in debt:
            rows.append({"article_id": a.id, "executor_id": None, "executor_name": "", "auto": True, "debt": True,
                         "name": f"{a.display_name} (из графиков)", "group": group, "values": debt[a.id]})
        for (article_id, executor_id), v in sorted(values.items(), key=lambda kv: labels.get(kv[0][1] or 0, "").lower()):
            if article_id == a.id and executor_id is not None:
                rows.append({"article_id": a.id, "executor_id": executor_id, "executor_name": labels[executor_id],
                             "name": a.display_name, "group": group, "values": v})
    return {"months": _months(budget), "rows": rows}


def investment_grid(db: Session, version: BudgetVersion) -> dict:
    """План инвестиций: по каждому проекту (действующему или с планом в версии) строки статей вложений."""
    budget = db.get(Budget, version.budget_id)
    values: dict[tuple[int, int], dict[str, Decimal]] = {}
    for op in db.scalars(select(Operation).where(Operation.budget_version_id == version.id, Operation.plan_kind == "inv")):
        amount = sum((p.amount or Decimal(0) for p in op.postings), Decimal("0.00"))
        values.setdefault((op.plan_project_id, op.article_id), {})[month_key(op.op_date.year, op.op_date.month)] = amount
    planned = {p for p, _ in values}
    projects = list(db.scalars(select(InvestmentProject).where(
        InvestmentProject.organization_id == budget.organization_id,
        (InvestmentProject.is_active & (InvestmentProject.status != "done")) | InvestmentProject.id.in_(planned or {0}),
    ).order_by(InvestmentProject.name)))
    articles = plan_articles(db, budget.organization_id, "inv")
    rows = []
    for project in projects:
        from app.services.investment_projects import project_name
        title = project_name(projects, project)
        if any(p.parent_id == project.id for p in projects):
            title += " / Общие затраты проекта"
        limit = f"{project.limit_amount:,.2f}".replace(",", " ").replace(".", ",")
        group = f"{title} — лимит {limit} ₽, {PROJECT_STATUSES[project.status]}"
        for a, _ in articles:
            rows.append({"project_id": project.id, "article_id": a.id, "name": a.display_name, "group": group,
                         "values": values.get((project.id, a.id), {})})
    return {"months": _months(budget), "rows": rows}


def executor_grid(db: Session, version: BudgetVersion, executor_id: int, branch: set[int] | None = None) -> dict:
    """План ЦФУ (отдел — вместе с его исполнителями) по всем ЦФО: строка — статья (итог), раскрытие — ЦФО.
    branch — ограничение ветки ЦФО (руководитель ЦФО)."""
    budget = db.get(Budget, version.budget_id)
    ids = [executor_id, *db.scalars(select(Executor.id).where(Executor.parent_id == executor_id))]
    query = select(Operation).where(Operation.budget_version_id == version.id, Operation.plan_kind == "pl",
                                    Operation.plan_executor_id.in_(ids))
    if branch is not None:
        query = query.where(Operation.plan_cfo_id.in_(branch))
    totals: dict[int, dict[str, Decimal]] = {}
    parts: dict[int, dict[int, dict[str, Decimal]]] = {}
    for op in db.scalars(query):
        amount = sum((p.amount or Decimal(0) for p in op.postings), Decimal("0.00"))
        key = month_key(op.op_date.year, op.op_date.month)
        row = totals.setdefault(op.article_id, {})
        row[key] = row.get(key, Decimal("0.00")) + amount
        part = parts.setdefault(op.article_id, {}).setdefault(op.plan_cfo_id, {})
        part[key] = part.get(key, Decimal("0.00")) + amount
    labels = cfo_labels(db, budget.organization_id)
    return {
        "months": _months(budget),
        "rows": [{"article_id": a.id, "name": a.display_name, "group": group, "values": totals.get(a.id, {}),
                  "parts": [{"cfo_id": c, "name": labels.get(c, "?"), "values": v}
                            for c, v in sorted(parts.get(a.id, {}).items(), key=lambda kv: labels.get(kv[0], "").lower())]}
                 for a, group in plan_articles(db, budget.organization_id, "pl")],
    }


def has_children(db: Session, cfo_id: int | None) -> bool:
    return cfo_id is not None and db.scalar(select(Cfo.id).where(Cfo.parent_id == cfo_id).limit(1)) is not None


def branch_grid(db: Session, version: BudgetVersion, kind: str, cfo_id: int) -> dict:
    """Свод по ветке: план ЦФО вместе со всеми подчинёнными. В строке статьи — итог, в раскрытии —
    «свой план» ЦФО и итог каждого непосредственно подчинённого ЦФО (с его подчинёнными)."""
    budget = db.get(Budget, version.budget_id)
    root = db.get(Cfo, cfo_id)
    depth = len(str(root.path).split("."))
    branch = {c.id: c for c in db.scalars(select(Cfo).where(Cfo.path.op("<@")(root.path)))}
    query = select(Operation).where(Operation.budget_version_id == version.id, Operation.plan_kind == kind,
                                    Operation.plan_cfo_id.in_(list(branch)))
    totals: dict[int, dict[str, Decimal]] = {}
    parts: dict[int, dict[int, dict[str, Decimal]]] = {}  # статья → (ЦФО свой / подчинённый) → месяцы
    for op in db.scalars(query):
        amount = sum((p.amount or Decimal(0) for p in op.postings), Decimal("0.00"))
        key = month_key(op.op_date.year, op.op_date.month)
        path = str(branch[op.plan_cfo_id].path).split(".")
        bucket = cfo_id if len(path) == depth else int(path[depth])
        row = totals.setdefault(op.article_id, {})
        row[key] = row.get(key, Decimal("0.00")) + amount
        part = parts.setdefault(op.article_id, {}).setdefault(bucket, {})
        part[key] = part.get(key, Decimal("0.00")) + amount

    def title(bucket: int) -> str:
        return f"{root.name} — свой план" if bucket == cfo_id else branch[bucket].name

    def order(bucket: int) -> tuple:
        return (bucket != cfo_id, branch[bucket].name.lower())

    return {
        "months": _months(budget),
        "rows": [{"article_id": a.id, "name": a.display_name, "group": group, "values": totals.get(a.id, {}),
                  "parts": [{"cfo_id": b, "name": title(b), "values": v}
                            for b, v in sorted(parts.get(a.id, {}).items(), key=lambda kv: order(kv[0]))]}
                 for a, group in plan_articles(db, budget.organization_id, kind)],
    }


def copy_plan(db: Session, source: BudgetVersion, target: BudgetVersion, user: User) -> int:
    """Скопировать все плановые операции версии (ежемесячный пересмотр)."""
    count = 0
    for op in db.scalars(select(Operation).where(Operation.budget_version_id == source.id)):
        clone = Operation(
            organization_id=op.organization_id, legal_entity_id=op.legal_entity_id, number=0, op_date=op.op_date,
            article_id=op.article_id, description=op.description, status="plan", created_by=user.id,
            budget_version_id=target.id, plan_kind=op.plan_kind, plan_cfo_id=op.plan_cfo_id,
            plan_executor_id=op.plan_executor_id, plan_project_id=op.plan_project_id, plan_auto=op.plan_auto,
            plan_debt_id=op.plan_debt_id,
        )
        columns = ["line_no", "debit_account_id", "credit_account_id", "amount", "currency_id", "amount_rub",
                   "amount_rub_manual", "quantity"]
        columns += [analytic_column(side, kind) for side in ("debit", "credit") for kind in ANALYTIC_COLUMNS]
        clone.postings = [Posting(**{c: getattr(p, c) for c in columns}) for p in op.postings]
        db.add(clone)
        count += 1
    for v in db.scalars(select(PlanVolume).where(PlanVolume.budget_version_id == source.id)):  # план объёмов
        db.add(PlanVolume(budget_version_id=target.id, cfo_id=v.cfo_id, nomenclature_id=v.nomenclature_id, kind=v.kind,
                          discount_cfo_id=v.discount_cfo_id, month=v.month, quantity=v.quantity))
    db.flush()
    return count


# --- Бюджет в Excel: скачать текущий план и загрузить исправленный ---


def cfo_labels(db: Session, organization_id: int, only: set[int] | None = None) -> dict[int, str]:
    """ЦФО → «Компания / Направление / …» (действующие; only — ограничение веткой)."""
    cfos = list(db.scalars(select(Cfo).where(Cfo.organization_id == organization_id)))
    names = {c.id: c.name for c in cfos}
    return {c.id: " / ".join(names[int(i)] for i in str(c.path).split("."))
            for c in cfos if c.is_active and (only is None or c.id in only)}


def plan_xlsx(db: Session, version: BudgetVersion, kind: str, cfo_ids: list[int | None]) -> bytes:
    budget = db.get(Budget, version.budget_id)
    labels = cfo_labels(db, budget.organization_id)
    wb = Workbook()
    ws = wb.active
    ws.title = "План ОПиУ" if kind == "pl" else "План ДДС"
    header = ["ЦФО", "Статья", "ЦФУ", *(MONTH_TITLES[m - 1] for m in budget.months)]
    ws.append(header)
    for i, title in enumerate(header, start=1):
        cell = ws.cell(row=1, column=i)
        cell.font, cell.fill = Font(bold=True), PatternFill("solid", fgColor="E8EEF8")
        ws.column_dimensions[get_column_letter(i)].width = 40 if i <= 2 else 24 if i == 3 else 14
    ws.freeze_panes = "D2"
    for cfo_id in cfo_ids:
        data = grid(db, version, kind, cfo_id)
        for row in data["rows"]:
            if row.get("auto"):
                continue  # из плана объёмов — не загружается обратно
            ws.append([labels.get(cfo_id, "") if cfo_id else "", row["name"], row.get("executor_name", ""),
                       *(row["values"].get(m["key"]) for m in data["months"])])
            for i in range(4, len(header) + 1):
                ws.cell(row=ws.max_row, column=i).number_format = "#,##0.00"
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


@dataclass
class PlanImportResult:
    rows: int = 0
    changed: int = 0
    errors: list[RowError] = field(default_factory=list)


def import_plan(db: Session, version: BudgetVersion, kind: str, raw: bytes, user: User,
                branch: set[int] | None = None, guard=None) -> PlanImportResult:
    """Строка файла: ЦФО + статья + суммы по месяцам; пустая ячейка или 0 — ячейка плана очищается.
    Строка с ошибкой не загружается (номер и причина — в результате). guard — как у set_cells."""
    budget = db.get(Budget, version.budget_id)
    if guard is None and version.status != "draft":
        raise PlanError("Загружать план можно только в черновик версии")
    columns = [Column("ЦФО", "cfo"), Column("Статья", "article", True), Column("ЦФУ", "executor")]
    columns += [Column(MONTH_TITLES[m - 1], f"m{m}") for m in budget.months]
    rows = _read_rows(raw, columns)
    cfos = cfo_lookup(db, budget.organization_id)
    plan_items = [a for a, _ in plan_articles(db, budget.organization_id, kind)]
    articles = {a.display_name.lower(): a for a in plan_items}  # как в выгрузке: «код путь»
    article_lookup = ArticleLookup(plan_items)
    executors = executor_lookup(db, budget.organization_id, active_only=False)
    result = PlanImportResult(rows=len(rows))
    for number, row in rows:
        try:
            cfo_text = _text(row.get("cfo"))
            cfo_id = None
            if cfo_text:
                cfo_id = cfos.find(cfo_text)  # код, путь или название
            if kind == "pl" and cfo_id is None:
                raise RowProblem("Не указан ЦФО")
            if branch is not None and cfo_id not in branch:
                raise RowProblem("ЦФО вне вашей ветки")
            article_text = _text(row.get("article"))
            article = articles.get(article_text.lower())
            if article is None:
                try:  # код, «код название» или название
                    article = article_lookup.find(article_text, "Статья")
                except RowProblem:
                    raise RowProblem(f"Статьи «{article_text}» нет в плане {'ОПиУ' if kind == 'pl' else 'ДДС'}") from None
            executor_text = _text(row.get("executor"))
            executor_id = None
            if executor_text:
                executor_id = executors.find(executor_text)
            cells = []
            for m in budget.months:
                value = row.get(f"m{m}")
                amount = None if _text(value) in ("", "0") else _decimal(value, MONTH_TITLES[m - 1], 2)
                cells.append(Cell(article.id, m, amount))
            with db.begin_nested():
                result.changed += set_cells(db, version, kind, cfo_id, cells, user, executor_id, guard=guard)
        except (RowProblem, PlanError) as exc:
            result.errors.append(RowError(number, str(exc)))
    return result


def branch_xlsx(db: Session, version: BudgetVersion, kind: str, cfo_id: int) -> bytes:
    """Свод по ветке ЦФО в Excel: статья (итог) и под ней свой план и подчинённые ЦФО."""
    budget = db.get(Budget, version.budget_id)
    data = branch_grid(db, version, kind, cfo_id)
    keys = [m["key"] for m in data["months"]]
    rows = []
    for row in data["rows"]:
        if not row["values"]:
            continue
        values = [row["values"].get(k, Decimal("0.00")) for k in keys]
        rows.append((0, [row["name"], *values, sum(values, Decimal("0.00"))], True))
        for part in row["parts"]:
            values = [part["values"].get(k, Decimal("0.00")) for k in keys]
            rows.append((1, [part["name"], *values, sum(values, Decimal("0.00"))]))
    totals = [sum((r["values"].get(k, Decimal("0.00")) for r in data["rows"]), Decimal("0.00")) for k in keys]
    return xlsx.build(f"Свод плана ОПиУ: {db.get(Cfo, cfo_id).name}",
                      f"{budget.title}, версия {version.number} «{version.name}»",
                      [xlsx.XlsxColumn("Статья / ЦФО", 45)] + [xlsx.XlsxColumn(m["title"], 13, True) for m in data["months"]]
                      + [xlsx.XlsxColumn("Итого", 14, True)],
                      rows, ["Итого", *totals, sum(totals, Decimal("0.00"))])

