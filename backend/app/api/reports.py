"""Отчёты (docs/TZ.md, раздел 12). Просмотр — право VIEW (отчёты видят все, у кого есть доступ
к организации). Расшифровка любой цифры — /reports/lines с теми же фильтрами."""

import datetime as dt
from dataclasses import replace
from decimal import Decimal, DecimalException
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.access import branch_ids, cfo_scope, executor_scope, forbid_scoped, get_organization_viewer
from app.api.deps import CurrentUser, DbSession
from app.core.analytics import ANALYTIC_TITLES, AnalyticKind
from app.core.permissions import Perm
from app.models import (
    Account,
    Article,
    Budget,
    BudgetVersion,
    Cfo,
    Executor,
    InvestmentProject,
    LegalEntity,
    PlanItogEvent,
    User,
    Warehouse,
)
from app.models.journal import ANALYTIC_COLUMNS, OPERATION_STATUSES
from app.services import report_xlsx as xlsx
from app.core.money import round_money
from app.services import financial_model, management_report, method_plan, report_compare, reports
from app.services.articles import subtree_ids
from app.services.excel_import import XLSX_TYPE
from app.services.reports import ReportFilter
from app.models.article import PLAN_METHODS as PLAN_METHOD_TITLES

router = APIRouter(prefix="/api/organizations/{organization_id}/reports", tags=["Отчёты"])


def report_filter(
    organization_id: int,
    user: CurrentUser,
    db: DbSession,
    date_from: dt.date,
    date_to: dt.date,
    legal_entity_id: int | None = None,
    cfo_id: int | None = None,
    drafts: bool = False,
    executor_id: int | None = None,
    view: Literal["cfo", "ceo"] = "cfo",
) -> ReportFilter:
    """Общие фильтры отчётов + проверка права просмотра и принадлежности юрлица и ЦФО организации.
    Руководитель ЦФО — отчёты по своей ветке, руководитель ЦФУ — по своему ЦФУ (docs/TZ.md, «Детали 22.5»)."""
    get_organization_viewer(db, user, organization_id)
    if date_from > date_to:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Начало периода позже его конца")
    for model, value, title in ((LegalEntity, legal_entity_id, "Юрлицо"), (Cfo, cfo_id, "ЦФО")):
        if value is not None:
            obj = db.get(model, value)
            if obj is None or obj.organization_id != organization_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"{title} не найдено в этой организации")
    scope = cfo_scope(db, user, organization_id)
    if scope is not None:
        # руководитель ЦФО видит отчёты только по своей ветке
        if cfo_id is None:
            cfo_id = scope
        elif cfo_id not in branch_ids(db, scope):
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="ЦФО не найдено в вашей ветке")
    executor_ids = None
    if executor_id is not None:
        executor = db.get(Executor, executor_id)
        if executor is None or executor.organization_id != organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="ЦФУ не найден в этой организации")
        executor_ids = (executor.id, *db.scalars(select(Executor.id).where(Executor.parent_id == executor.id)))
    own_executors = executor_scope(db, user, organization_id)
    if own_executors is not None:
        if executor_ids is None:
            executor_ids = tuple(sorted(own_executors))
        elif not set(executor_ids) <= own_executors:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="ЦФУ не найден среди ваших")
    return ReportFilter(organization_id, date_from, date_to, legal_entity_id, cfo_id, drafts,
                        executor_ids=executor_ids, ceo=view == "ceo")


Filter = Annotated[ReportFilter, Depends(report_filter)]


class BalancesOut(BaseModel):
    opening_debit: Decimal
    opening_credit: Decimal
    debit: Decimal
    credit: Decimal
    closing_debit: Decimal
    closing_credit: Decimal


class OsvRowOut(BalancesOut):
    account_id: int
    code: str
    name: str
    parent_id: int | None
    has_analytics: bool


class OsvOut(BaseModel):
    rows: list[OsvRowOut]
    total: BalancesOut


class DetailRowOut(BalancesOut):
    value: int | None
    name: str


class DetailsOut(BaseModel):
    kind: str
    kinds: list[dict[str, str]]  # аналитики счёта, по которым можно раскрыть
    rows: list[DetailRowOut]
    total: BalancesOut


class DrillRowOut(BaseModel):
    operation_id: int
    number: int
    op_date: dt.date
    status: str
    description: str
    account: str
    corr_account: str
    side: str
    debit: Decimal | None
    credit: Decimal | None
    analytics: str


class DrillOut(BaseModel):
    rows: list[DrillRowOut]
    count: int
    limit: int
    debit: Decimal
    credit: Decimal


def _osv(db: Session, f: ReportFilter) -> OsvOut:
    result = reports.osv(db, f)
    return OsvOut(
        rows=[OsvRowOut(account_id=r.account_id, code=r.code, name=r.name, parent_id=r.parent_id,
                        has_analytics=r.has_analytics, **r.balances.out()) for r in result.rows],
        total=BalancesOut(**result.total_out),
    )


@router.get("/osv", response_model=OsvOut)
def get_osv(f: Filter, db: DbSession):
    return _osv(db, f)


def _account_with_analytics(db: Session, account_id: int) -> Account:
    account = db.get(Account, account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Счёт не найден")
    return account


@router.get("/osv/details", response_model=DetailsOut)
def get_osv_details(f: Filter, db: DbSession, account_id: int, kind: AnalyticKind | None = None):
    """ОСВ по одному счёту в разрезе одной из его аналитик (по умолчанию — первой)."""
    account = _account_with_analytics(db, account_id)
    kinds = [a.kind for a in account.analytics]
    if not kinds:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"По счёту {account.code} аналитика не ведётся")
    chosen = (kind.value if kind else None) or kinds[0]
    if chosen not in kinds:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"По счёту {account.code} эта аналитика не ведётся")
    rows, total = reports.osv_details(db, f, account_id, chosen)
    return DetailsOut(
        kind=chosen,
        kinds=[{"code": k, "title": ANALYTIC_TITLES[AnalyticKind(k)]} for k in kinds],
        rows=[DetailRowOut(value=r.value, name=r.name, **r.balances.out()) for r in rows],
        total=BalancesOut(**total),
    )


def _analytics_param(values: list[str]) -> dict[str, int | None]:
    """«kind:id» или «kind:none» → {kind: id | None}."""
    result: dict[str, int | None] = {}
    for item in values:
        kind, _, value = item.partition(":")
        if kind not in ANALYTIC_COLUMNS or not (value == "none" or value.isdigit()):
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=f"Неверный фильтр аналитики «{item}»")
        result[kind] = None if value == "none" else int(value)
    return result


@router.get("/lines", response_model=DrillOut)
def get_lines(
    f: Filter,
    db: DbSession,
    period: Literal["opening", "turnover", "closing"] = "turnover",
    account_id: Annotated[list[int] | None, Query()] = None,
    side: Literal["debit", "credit"] | None = None,
    a: Annotated[list[str] | None, Query(description="аналитика: kind:id или kind:none")] = None,
    a_tree: Annotated[list[str] | None, Query(description="статья вместе с подстатьями: kind:id")] = None,
    exclude_corr_account_id: Annotated[list[int] | None, Query()] = None,
    opening: bool | None = None,
    plan_version_id: int | None = None,
    project_id: int | None = None,
    project_part: Literal["fact", "paid"] = "fact",
    intragroup: bool = False,
    pl_section: Annotated[list[str] | None, Query(description="только статьи ОПиУ этих разделов (дашборд)")] = None,
    limit: Annotated[int, Query(ge=1, le=reports.DRILL_MAX)] = reports.DRILL_LIMIT,
):
    """Расшифровка: проводки, из которых сложилась цифра отчёта (те же условия отбора).
    plan_version_id — плановые операции этой версии бюджета вместо факта."""
    if plan_version_id is not None:
        _check_version(db, f.organization_id, plan_version_id)
        months = [c.key for c in reports.month_columns(f.date_from, f.date_to)[:-1]]
        f = replace(f, plan_versions=tuple((m, plan_version_id) for m in months))
    analytics_in = None
    investment_ids = None
    if project_id is not None:  # факт инвестпроекта: его ОС (вложения) или договоры (оплаты)
        project = db.get(InvestmentProject, project_id)
        if project is None or project.organization_id != f.organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Инвестпроект не найден")
        from app.services.investment_projects import branch_ids as investment_branch
        investment_ids = list(investment_branch(db, project_id))
        if project_part == "paid":
            account_id = None
    for kind, article_id in _analytics_param(a_tree or []).items():  # группа статей — вся её ветка
        article = db.get(Article, article_id) if kind in ("cash_flow_item", "pl_item") and article_id else None
        if article is None or article.organization_id != f.organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Статья не найдена")
        analytics_in = {**(analytics_in or {}), kind: subtree_ids(db, article_id)}
    if pl_section:  # расходы дашборда: статьи ОПиУ этих разделов
        ids = list(db.scalars(select(Article.id).where(Article.organization_id == f.organization_id,
                                                       Article.pl_section.in_(pl_section))))
        analytics_in = {**(analytics_in or {}), "pl_item": ids or [0]}
    result = reports.drill(db, f, period, account_ids=account_id, side=side, analytics=_analytics_param(a or []),
                           exclude_corr_account_ids=exclude_corr_account_id, opening=opening,
                           analytics_in=analytics_in, intragroup=intragroup, limit=limit,
                           investment_project_ids=investment_ids,
                           investment_paid=project_id is not None and project_part == "paid")
    return DrillOut(rows=result.rows, count=result.count, limit=limit, debit=result.debit, credit=result.credit)


@router.get("/lines.xlsx")
def get_lines_xlsx(f: Filter, db: DbSession, data: Annotated[DrillOut, Depends(get_lines)]):
    """Расшифровка в Excel: те же параметры, что у /lines (передайте limit, чтобы выгрузить больше 1000 проводок)."""
    rows = [(0, [r.op_date, r.number, OPERATION_STATUSES.get(r.status, r.status), r.account, r.corr_account,
                 r.analytics, r.description, r.debit, r.credit]) for r in data.rows]
    content = xlsx.build(
        "Расшифровка", _subtitle(db, f) + (f". Показаны первые {data.limit} из {data.count}" if data.count > data.limit else ""),
        [xlsx.XlsxColumn("Дата", 12), xlsx.XlsxColumn("№", 8), xlsx.XlsxColumn("Статус", 12),
         xlsx.XlsxColumn("Счёт", 9), xlsx.XlsxColumn("Корр.", 9), xlsx.XlsxColumn("Аналитика", 45),
         xlsx.XlsxColumn("Описание", 45), xlsx.XlsxColumn("Дебет", 16, True), xlsx.XlsxColumn("Кредит", 16, True)],
        rows, ["Итого", "", "", "", "", "", "", data.debit, data.credit],
    )
    return _xlsx(content, f"rasshifrovka_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


class ColumnOut(BaseModel):
    key: str
    title: str
    date_from: dt.date
    date_to: dt.date
    drill: dict | None = None  # колонка по ЦФО: cfo_id (ветка) или a («cfo:ID» / «cfo:none»)


class ReportRowOut(BaseModel):
    key: str
    title: str
    level: int
    kind: str
    values: dict[str, Decimal]
    drill: dict | None
    parent: str | None = None
    compare: dict[str, Decimal] | None = None  # сумма для сравнения по колонкам (переключатель «Сравнить»)
    better: int = 1  # рост суммы — лучше (1) / хуже (−1) / без оценки (0)


class ColumnsReportOut(BaseModel):
    """Отчёт с колонками по месяцам (ДДС, ОПиУ)."""

    columns: list[ColumnOut]
    money_account_ids: list[int] = []
    rows: list[ReportRowOut]
    compare: str | None = None  # year / month / avg6
    compare_title: str = ""
    revenue: dict[str, Decimal] | None = None  # выручка ОПиУ по колонкам (переключатель «Косты»)


# Сравнение с другим периодом и «косты» (docs/TZ.md, раздел 27, «Детали 17.1»)
CompareMode = Literal["year", "month", "avg6"] | None


def _row_values(result: reports.ColumnsResult) -> dict[str, dict[str, Decimal]]:
    return {r.key: r.values for r in result.rows}


def _with_extras(db: Session, f: ReportFilter, out: ColumnsReportOut, build, compare: CompareMode,
                 costs: bool, by_cfo: bool = False) -> ColumnsReportOut:
    if compare and by_cfo:  # колонки по направлениям: тот же отчёт за сдвинутый период, колонки — те же ЦФО
        if compare == "avg6":
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                                detail="Среднее за 6 месяцев — только для отчёта по месяцам")
        months = -12 if compare == "year" else -1
        other = replace(f, date_from=report_compare.shift(f.date_from, months),
                        date_to=report_compare.shift(f.date_to, months))
        values = _row_values(reports.pl(db, other, by_cfo=True))
        for row in out.rows:
            row.compare = {c.key: values.get(row.key, {}).get(c.key, Decimal("0.00")) for c in out.columns}
        out.compare, out.compare_title = compare, report_compare.MODES[compare]
    elif compare:
        values = report_compare.compare(f, compare, lambda other: _row_values(build(db, other)))
        for row in out.rows:
            row.compare = {c.key: values.get(row.key, {}).get(c.key, Decimal("0.00")) for c in out.columns}
        out.compare, out.compare_title = compare, report_compare.MODES[compare]
    if costs:
        revenue = next((r for r in reports.pl(db, f, by_cfo=by_cfo).rows if r.key == "revenue"), None)
        out.revenue = {c.key: revenue.values.get(c.key, Decimal("0.00")) if revenue else Decimal("0.00")
                       for c in out.columns}
    return out


def _dds(db: Session, f: ReportFilter, compare: CompareMode = None, costs: bool = False) -> ColumnsReportOut:
    result = reports.dds(db, f)
    out = ColumnsReportOut(
        columns=[c.__dict__ for c in result.columns], money_account_ids=result.money_account_ids,
        rows=[r.__dict__ for r in result.rows],
    )
    return _with_extras(db, f, out, reports.dds, compare, costs)


PlColumns = Literal["month", "cfo"]


def _pl(db: Session, f: ReportFilter, compare: CompareMode = None, costs: bool = False,
        by: PlColumns = "month") -> ColumnsReportOut:
    result = reports.pl(db, f, by_cfo=by == "cfo")
    out = ColumnsReportOut(columns=[c.__dict__ for c in result.columns], rows=[r.__dict__ for r in result.rows])
    return _with_extras(db, f, out, reports.pl, compare, costs, by_cfo=by == "cfo")


@router.get("/pl", response_model=ColumnsReportOut)
def get_pl(f: Filter, db: DbSession, compare: CompareMode = None, costs: bool = False, by: PlColumns = "month"):
    """ОПиУ; by=cfo — колонки по направлениям; view=ceo — без внутренних оборотов (docs/TZ.md, раздел 29)."""
    return _pl(db, f, compare, costs, by)


def _balance(db: Session, f: ReportFilter) -> ColumnsReportOut:
    result = reports.balance(db, f)
    return ColumnsReportOut(columns=[c.__dict__ for c in result.columns], rows=[r.__dict__ for r in result.rows])


@router.get("/balance", response_model=ColumnsReportOut)
def get_balance(f: Filter, db: DbSession):
    """Управленческий баланс на начало (день перед началом периода) и на конец периода."""
    return _balance(db, f)


class BalanceDetailOut(BaseModel):
    account_id: int
    account: str
    analytics: dict[str, int | None]
    name: str
    amount: Decimal


class BalanceDetailsOut(BaseModel):
    line: str
    title: str
    date: dt.date
    rows: list[BalanceDetailOut]
    total: Decimal


@router.get("/balance/details", response_model=BalanceDetailsOut)
def get_balance_details(f: Filter, db: DbSession, line: str):
    """Строка баланса с развёрнутым сальдо (дебиторка, кредиторка): по счетам и контрагентам на дату date_to."""
    if line not in reports.BALANCE_LINES:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Нет такой строки баланса")
    rows = reports.balance_details(db, f, line)
    return BalanceDetailsOut(line=line, title=reports.BALANCE_LINES[line][1], date=f.date_to,
                             rows=[r.__dict__ for r in rows], total=sum((r.amount for r in rows), reports.ZERO))


class DebtRowOut(BaseModel):
    key: str
    parent: str | None
    title: str
    account: str
    receivable: Decimal
    advance_paid: Decimal
    payable: Decimal
    advance_received: Decimal
    opening: Decimal
    saldo: Decimal
    drill: dict


class DebtsOut(BaseModel):
    rows: list[DebtRowOut]
    total: dict[str, Decimal]


def _debts(db: Session, f: ReportFilter) -> DebtsOut:
    rows, total = reports.debts(db, f)
    return DebtsOut(rows=[DebtRowOut(key=r.key, parent=r.parent, title=r.title, account=r.account,
                                     drill=r.drill, **r.values) for r in rows], total=total)


@router.get("/debts", response_model=DebtsOut)
def get_debts(f: Filter, db: DbSession):
    """Дебиторская и кредиторская задолженность на конец периода по контрагентам и договорам."""
    return _debts(db, f)


def _check_version(db: Session, organization_id: int, version_id: int) -> BudgetVersion:
    version = db.get(BudgetVersion, version_id)
    if version is None or db.get(Budget, version.budget_id).organization_id != organization_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Версия бюджета не найдена")
    return version


class PlanFactColumn(BaseModel):
    key: str
    title: str
    date_from: dt.date
    date_to: dt.date
    version_id: int | None
    version_title: str | None


class PlanFactOut(BaseModel):
    kind: str
    columns: list[PlanFactColumn]
    money_account_ids: list[int]
    rows: list[dict]


def _plan_fact(db: Session, f: ReportFilter, kind: str, version_id: int | None) -> PlanFactOut:
    if version_id is not None:
        _check_version(db, f.organization_id, version_id)
    result = reports.plan_fact(db, f, kind, version_id)
    titles = {}
    for v_id in set(result.plan_versions.values()):
        version = db.get(BudgetVersion, v_id)
        titles[v_id] = f"{db.get(Budget, version.budget_id).title}: {version.name}"
    columns = []
    for c in result.columns:
        v_id = result.plan_versions.get(c.key)
        columns.append(PlanFactColumn(key=c.key, title=c.title, date_from=c.date_from, date_to=c.date_to,
                                      version_id=v_id, version_title=titles.get(v_id)))
    return PlanFactOut(kind=kind, columns=columns, money_account_ids=result.money_account_ids, rows=result.rows)


@router.get("/plan-fact", response_model=PlanFactOut)
def get_plan_fact(f: Filter, db: DbSession, kind: Literal["pl", "cf"] = "pl", version_id: int | None = None):
    """План/факт по ОПиУ или ДДС. Без version_id — по каждому месяцу актуальный утверждённый бюджет
    (месяц, иначе квартал, иначе год)."""
    return _plan_fact(db, f, kind, version_id)


@router.get("/dds", response_model=ColumnsReportOut)
def get_dds(f: Filter, db: DbSession, compare: CompareMode = None, costs: bool = False):
    return _dds(db, f, compare, costs)


# --- Excel ---


def _subtitle(db: Session, f: ReportFilter) -> str:
    parts = [f"Период: {f.date_from:%d.%m.%Y} — {f.date_to:%d.%m.%Y}"]
    if f.legal_entity_id:
        parts.append(f"Юрлицо: {db.get(LegalEntity, f.legal_entity_id).short_name}")
    if f.cfo_id:
        parts.append(f"ЦФО: {db.get(Cfo, f.cfo_id).name} (с подчинёнными)")
    if f.executor_ids:
        parts.append(f"ЦФУ: {db.get(Executor, f.executor_ids[0]).name}")
    parts.append("с черновиками" if f.with_drafts else "только проведённые операции")
    return "; ".join(parts)


BALANCE_COLUMNS = [
    xlsx.XlsxColumn("Сальдо на начало, Дт", 17, True), xlsx.XlsxColumn("Сальдо на начало, Кт", 17, True),
    xlsx.XlsxColumn("Обороты, Дт", 17, True), xlsx.XlsxColumn("Обороты, Кт", 17, True),
    xlsx.XlsxColumn("Сальдо на конец, Дт", 17, True), xlsx.XlsxColumn("Сальдо на конец, Кт", 17, True),
]
BALANCE_KEYS = ["opening_debit", "opening_credit", "debit", "credit", "closing_debit", "closing_credit"]


def _xlsx(content: bytes, filename: str) -> Response:
    return Response(content, media_type=XLSX_TYPE, headers={"Content-Disposition": f'attachment; filename="{filename}"'})


@router.get("/osv.xlsx")
def get_osv_xlsx(f: Filter, db: DbSession):
    data = _osv(db, f)
    by_id = {r.account_id: r for r in data.rows}

    def level(row) -> int:
        depth, parent = 0, row.parent_id
        while parent in by_id:
            depth, parent = depth + 1, by_id[parent].parent_id
        return depth

    rows = [(level(r), [r.code, r.name] + [getattr(r, k) for k in BALANCE_KEYS]) for r in data.rows]
    total = ["Итого", ""] + [getattr(data.total, k) for k in BALANCE_KEYS]
    content = xlsx.build(
        "Оборотно-сальдовая ведомость", _subtitle(db, f),
        [xlsx.XlsxColumn("Счёт", 10), xlsx.XlsxColumn("Наименование", 40)] + BALANCE_COLUMNS, rows, total,
    )
    return _xlsx(content, f"osv_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


def change_pct(value: Decimal, base: Decimal) -> Decimal | None:
    """Отклонение в процентах: насколько сумма больше (меньше) по модулю, чем сумма для сравнения."""
    if not base:
        return None
    if (value >= 0) == (base > 0):
        return round_money((abs(value) - abs(base)) / abs(base) * 100)
    return round_money((value - base) / abs(base) * 100)


def share_pct(value: Decimal, revenue: Decimal) -> Decimal | None:
    return round_money(abs(value) / revenue * 100) if revenue and revenue > 0 else None


def extra_cells(value, base, revenue) -> list:
    """Колонки Excel после суммы: сравнение и отклонение, % выручки — если переключатели включены."""
    cells = []
    if base is not None:
        cells += [base, change_pct(value or Decimal("0.00"), base)]
    if revenue is not None:
        cells.append(share_pct(value or Decimal("0.00"), revenue))
    return cells


def extra_columns(title: str, compare: bool, costs: bool) -> list:
    cols = []
    if compare:
        cols += [xlsx.XlsxColumn(f"{title}: сравнение", 15, True), xlsx.XlsxColumn(f"{title}: откл. %", 10, True)]
    if costs:
        cols.append(xlsx.XlsxColumn(f"{title}: % выручки", 10, True))
    return cols


def _columns_xlsx(title: str, data: ColumnsReportOut, subtitle: str, first_title: str = "Статья") -> bytes:
    if data.compare:
        subtitle += f"; сравнение {data.compare_title}"
    rows = []
    for r in data.rows:
        values = [r.title]
        for c in data.columns:
            value = r.values.get(c.key) if r.values else None
            values.append(value)
            values += extra_cells(value, r.compare.get(c.key) if r.compare is not None else None,
                                  data.revenue.get(c.key) if data.revenue is not None else None)
        rows.append((r.level, values, r.kind in ("balance", "section", "total", "title")))
    columns = [xlsx.XlsxColumn(first_title, 45)]
    for c in data.columns:
        columns += [xlsx.XlsxColumn(c.title, 16, True), *extra_columns(c.title, bool(data.compare),
                                                                        data.revenue is not None)]
    return xlsx.build(title, subtitle, columns, rows)


@router.get("/dds.xlsx")
def get_dds_xlsx(f: Filter, db: DbSession, compare: CompareMode = None, costs: bool = False):
    content = _columns_xlsx("Движение денежных средств", _dds(db, f, compare, costs), _subtitle(db, f))
    return _xlsx(content, f"dds_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


@router.get("/pl.xlsx")
def get_pl_xlsx(f: Filter, db: DbSession, compare: CompareMode = None, costs: bool = False, by: PlColumns = "month"):
    title = "Отчёт о прибылях и убытках" + (" (бюджет CEO)" if f.ceo else "")
    content = _columns_xlsx(title, _pl(db, f, compare, costs, by), _subtitle(db, f))
    return _xlsx(content, f"pl_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


@router.get("/balance.xlsx")
def get_balance_xlsx(f: Filter, db: DbSession):
    content = _columns_xlsx("Управленческий баланс", _balance(db, f), _subtitle(db, f), "Показатель")
    return _xlsx(content, f"balance_{f.date_to:%Y-%m-%d}.xlsx")


DEBT_XLSX = [("receivable", "Дебиторская задолженность"), ("advance_paid", "Авансы выданные"),
             ("payable", "Кредиторская задолженность"), ("advance_received", "Авансы полученные"),
             ("opening", "Сальдо на начало"), ("saldo", "Сальдо на конец")]


@router.get("/debts.xlsx")
def get_debts_xlsx(f: Filter, db: DbSession):
    data = _debts(db, f)
    rows = [(1 if r.parent else 0, [r.title, r.account] + [getattr(r, k) for k, _ in DEBT_XLSX], r.parent is None)
            for r in data.rows]
    content = xlsx.build(
        "Дебиторская и кредиторская задолженность", _subtitle(db, f),
        [xlsx.XlsxColumn("Контрагент / договор", 45), xlsx.XlsxColumn("Счёт", 9)]
        + [xlsx.XlsxColumn(t, 17, True) for _, t in DEBT_XLSX],
        rows, ["Итого", ""] + [data.total[k] for k, _ in DEBT_XLSX],
    )
    return _xlsx(content, f"debts_{f.date_to:%Y-%m-%d}.xlsx")


class StockRowOut(BaseModel):
    key: str
    parent: str | None
    title: str
    account: str
    unit: str
    opening_qty: Decimal
    opening_sum: Decimal
    in_qty: Decimal
    in_sum: Decimal
    out_qty: Decimal
    out_sum: Decimal
    closing_qty: Decimal
    closing_sum: Decimal
    drill: dict | None


class StockOut(BaseModel):
    rows: list[StockRowOut]
    total: dict[str, Decimal]
    accounts: list[dict]  # количественные счета для выбора


def _stock(db: Session, f: ReportFilter, account_id: int | None, warehouse_id: int | None) -> StockOut:
    if account_id is not None:
        account = db.get(Account, account_id)
        if account is None or not account.is_quantitative:
            raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Выберите количественный счёт")
    if warehouse_id is not None:
        warehouse = db.get(Warehouse, warehouse_id)
        if warehouse is None or warehouse.organization_id != f.organization_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail="Склад не найден в этой организации")
    rows, total = reports.stock(db, f, account_id, warehouse_id)
    accounts = [{"id": a.id, "code": a.code, "name": a.name} for a in
                db.scalars(select(Account).where(Account.code.in_(reports.STOCK_ROOTS)).order_by(Account.code))]
    return StockOut(rows=[StockRowOut(key=r.key, parent=r.parent, title=r.title, account=r.account, unit=r.unit,
                                      drill=r.drill, **r.values) for r in rows], total=total, accounts=accounts)


@router.get("/stock", response_model=StockOut)
def get_stock(f: Filter, db: DbSession, account_id: int | None = None, warehouse_id: int | None = None):
    """Склад: остатки и обороты по складам и номенклатуре (количество и сумма)."""
    return _stock(db, f, account_id, warehouse_id)


STOCK_XLSX = [("opening_qty", "Нач. остаток, кол-во"), ("opening_sum", "Нач. остаток, сумма"),
              ("in_qty", "Приход, кол-во"), ("in_sum", "Приход, сумма"), ("out_qty", "Расход, кол-во"),
              ("out_sum", "Расход, сумма"), ("closing_qty", "Кон. остаток, кол-во"), ("closing_sum", "Кон. остаток, сумма")]


@router.get("/stock.xlsx")
def get_stock_xlsx(f: Filter, db: DbSession, account_id: int | None = None, warehouse_id: int | None = None):
    data = _stock(db, f, account_id, warehouse_id)
    rows = [(1 if r.parent else 0, [r.title, r.account, r.unit] + [getattr(r, k) for k, _ in STOCK_XLSX],
             r.parent is None) for r in data.rows]
    content = xlsx.build(
        "Склад: остатки и обороты", _subtitle(db, f),
        [xlsx.XlsxColumn("Склад / номенклатура", 40), xlsx.XlsxColumn("Счёт", 8), xlsx.XlsxColumn("Ед.", 7)]
        + [xlsx.XlsxColumn(t, 14, money=k.endswith("sum"), quantity=k.endswith("qty")) for k, t in STOCK_XLSX],
        rows, ["Итого", "", ""] + [data.total[k] for k, _ in STOCK_XLSX],
    )
    return _xlsx(content, f"stock_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


class InvestmentsOut(BaseModel):
    plan_versions: dict[str, int]
    version_titles: dict[int, str]
    accounts: dict[str, int]  # 08 и 60 — для расшифровки факта
    rows: list[dict]
    total: dict[str, Decimal]


def _investments(db: Session, user, f: ReportFilter, version_id: int | None) -> InvestmentsOut:
    forbid_scoped(db, user, f.organization_id)
    if version_id is not None:
        _check_version(db, f.organization_id, version_id)
    result = reports.investments(db, f, version_id)
    titles = {}
    for v_id in set(result.plan_versions.values()):
        version = db.get(BudgetVersion, v_id)
        titles[v_id] = f"{db.get(Budget, version.budget_id).title}: {version.name}"
    accounts = {a.code: a.id for a in db.scalars(select(Account).where(Account.code.in_(("08", "60"))))}
    return InvestmentsOut(plan_versions=result.plan_versions, version_titles=titles, accounts=accounts,
                          rows=result.rows, total=result.total)


@router.get("/investments", response_model=InvestmentsOut)
def get_investments(f: Filter, user: CurrentUser, db: DbSession, version_id: int | None = None):
    """Инвестиции: лимит, план, факт вложений (за период и с начала проекта), оплачено, остаток лимита."""
    return _investments(db, user, f, version_id)


INVESTMENT_XLSX = [("limit", "Лимит"), ("plan", "План за период"), ("fact", "Вложено за период"),
                   ("fact_total", "Вложено с начала"), ("requested", "В заявках на имущество"),
                   ("paid", "Оплачено за период"), ("left", "Остаток до заявок"), ("available", "Доступно"),
                   ("leasing_amount", "Лизинг: стоимость с удорожанием"), ("leasing_quantity", "Лизинг: количество")]


@router.get("/investments.xlsx")
def get_investments_xlsx(f: Filter, user: CurrentUser, db: DbSession, version_id: int | None = None):
    data = _investments(db, user, f, version_id)
    content = xlsx.build(
        "Инвестиции: план и факт по проектам", _subtitle(db, f),
        [xlsx.XlsxColumn("Инвестпроект / подпроект", 40), xlsx.XlsxColumn("Источник инвестиций", 30),
         xlsx.XlsxColumn("Инвестор / банк", 30), xlsx.XlsxColumn("Откуда оплачено", 30)]
        + [xlsx.XlsxColumn(t, 16, k != "leasing_quantity") for k, t in INVESTMENT_XLSX],
        [(1 if r["parent_id"] else 0, [r["name"], r["funding_source"], r["funding_party"], r["payment_sources"]]
          + [r[k] for k, _ in INVESTMENT_XLSX])
         for r in data.rows],
        ["Итого", "", "", ""] + [data.total[k] for k, _ in INVESTMENT_XLSX],
    )
    return _xlsx(content, f"investments_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


@router.get("/plan-fact.xlsx")
def get_plan_fact_xlsx(f: Filter, db: DbSession, kind: Literal["pl", "cf"] = "pl", version_id: int | None = None):
    data = _plan_fact(db, f, kind, version_id)
    columns = [xlsx.XlsxColumn("Статья", 45)]
    for c in data.columns:
        columns += [xlsx.XlsxColumn(f"{c.title}: план", 15, True), xlsx.XlsxColumn(f"{c.title}: факт", 15, True),
                    xlsx.XlsxColumn(f"{c.title}: отклонение", 15, True)]
    columns.append(xlsx.XlsxColumn("Итого: % выполнения", 12))
    rows = []
    for r in data.rows:
        values = [r["title"]]
        for c in data.columns:
            v = r["values"].get(c.key) or {}
            values += [v.get("plan"), v.get("fact"), v.get("dev")]
        total = r["values"].get("total") or {}
        values.append(total.get("pct"))
        rows.append((r["level"], values, r["kind"] in ("section", "total", "title")))
    title = "План/факт: " + ("ОПиУ" if kind == "pl" else "ДДС")
    content = xlsx.build(title, _subtitle(db, f), columns, rows)
    return _xlsx(content, f"plan_fact_{kind}_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


# --- Управленческий отчёт по форме организации (docs/TZ.md, раздел 19, «Детали 9.4») ---


class ManagementRowOut(BaseModel):
    key: str
    id: int
    code: str | None
    title: str
    kind: str
    level: int
    parent: str | None
    note: str
    formula: str
    invert: bool
    error: str
    values: dict[str, dict[str, Decimal | None]]
    drill: dict | None
    compare: dict[str, Decimal] | None = None  # факт для сравнения (режим «факт»)
    better: int = 1
    value_format: str = "money"  # percent — доля (0,2534 = 25,34 %), 27.1
    cumulative: bool = False
    opening: Decimal = Decimal("0")
    opening_from: dt.date | None = None
    added: bool = False


class ManagementOut(BaseModel):
    form_loaded: bool
    mode: str
    columns: list[ColumnOut]
    rows: list[ManagementRowOut]
    compare: str | None = None
    compare_title: str = ""
    revenue: dict[str, Decimal] | None = None  # строка «Выручка со скидками» (переключатель «Косты»)
    revenue_title: str = ""
    # версия плана по месяцам («YYYY-MM» → id) — для окна плановых операций: ОПиУ и ДДС — свои версии
    plan_versions: dict[str, dict[str, int]] = {}


def _management(db: Session, f: ReportFilter, mode: str, version_id: int | None, compare: CompareMode = None,
                costs: bool = False) -> ManagementOut:
    if version_id is not None:
        _check_version(db, f.organization_id, version_id)
    plan_pl, plan_cf = management_report.plan_filters(db, f, version_id) if mode != "fact" else (None, None)
    columns, results = management_report.build(db, f, plan_pl, plan_cf)
    rows = []
    for r in results:
        values = {}
        for c in columns:
            fact, plan = r.fact[c.key], r.plan[c.key]
            values[c.key] = {"fact": fact if mode != "plan" else None, "plan": plan if mode != "fact" else None,
                             "dev": fact - plan if mode == "plan_fact" else None}
        rows.append(ManagementRowOut(
            key=f"row:{r.row.id}", id=r.row.id, code=r.row.code, title=r.row.name, kind=r.row.kind, level=r.level,
            parent=r.parent, note=r.row.note, formula=r.row.formula, invert=r.row.invert, error=r.error,
            values=values if r.row.kind != "header" else {}, drill=r.drill, better=r.better,
            value_format=r.row.value_format, cumulative=r.row.cumulative, opening=r.row.opening,
            opening_from=r.row.opening_from, added=r.row.added,
        ))
    versions = {kind: dict(pf.plan_versions) for kind, pf in (("pl", plan_pl), ("cf", plan_cf)) if pf is not None}
    out = ManagementOut(form_loaded=bool(results), mode=mode, columns=[c.__dict__ for c in columns], rows=rows,
                        plan_versions=versions)
    if mode == "fact" and compare and results:  # сравнение — только у факта
        def build(other: ReportFilter) -> dict[str, dict[str, Decimal]]:
            return {f"row:{x.row.id}": x.fact for x in management_report.build(db, other, None, None)[1]}

        values = report_compare.compare(f, compare, build)
        for row in out.rows:
            if row.kind != "header":
                row.compare = {c.key: values.get(row.key, {}).get(c.key, Decimal("0.00")) for c in columns}
        out.compare, out.compare_title = compare, report_compare.MODES[compare]
    if mode == "fact" and costs and results:
        revenue = management_report.revenue_row(results)
        out.revenue = {c.key: revenue.fact[c.key] if revenue else Decimal("0.00") for c in columns}
        out.revenue_title = f"{revenue.row.code or ''} {revenue.row.name}".strip() if revenue else ""
    return out


@router.get("/management", response_model=ManagementOut)
def get_management(f: Filter, db: DbSession, mode: Literal["fact", "plan", "plan_fact"] = "fact",
                   version_id: int | None = None, compare: CompareMode = None, costs: bool = False):
    return _management(db, f, mode, version_id, compare, costs)


class ModelAdjustmentIn(BaseModel):
    article_id: int
    percent: Decimal = Field(ge=-100, le=10000, allow_inf_nan=False, max_digits=10, decimal_places=4)
    month: int | None = Field(default=None, ge=1, le=12)


class ModelOverrideIn(BaseModel):
    row_id: int
    month: int = Field(ge=1, le=12)
    amount: Decimal = Field(allow_inf_nan=False, max_digits=18, decimal_places=2)


class FinancialModelIn(BaseModel):
    year: int = Field(ge=2000, le=2100)
    method: Literal["average", "same_month"] = "average"
    adjustments: list[ModelAdjustmentIn] = Field(default_factory=list, max_length=1000)
    overrides: list[ModelOverrideIn] = Field(default_factory=list, max_length=3000)
    cost_links: list[int] | None = Field(default=None, max_length=1000)


class FinancialModelRowOut(BaseModel):
    key: str
    id: int
    code: str | None
    title: str
    kind: str
    level: int
    parent: str | None
    formula: str
    invert: bool
    value_format: str
    cumulative: bool
    error: str
    article_id: int | None
    editable: bool
    better: int
    cost_linkable: bool
    values: dict[str, dict[str, Decimal]]


class ModelCostSummaryOut(BaseModel):
    article_id: int
    title: str
    base_share: Decimal | None
    scenario_share: Decimal | None


class FinancialModelOut(BaseModel):
    columns: list[ColumnOut]
    rows: list[FinancialModelRowOut]
    year: int
    source_months: list[str]
    source_mapping: dict[str, list[str]]
    warnings: list[str]
    has_data: bool
    source_title: str
    cost_links: list[int]
    cost_summary: list[ModelCostSummaryOut]
    revenue_title: str


@router.post("/financial-model", response_model=FinancialModelOut)
def calculate_financial_model(f: Filter, db: DbSession, data: FinancialModelIn):
    """Только расчёт над доступным пользователю фактом. Не создаёт плановых операций."""
    try:
        return financial_model.calculate(db, f, data.year, data.method,
            [financial_model.Adjustment(**x.model_dump()) for x in data.adjustments],
            [financial_model.Override(**x.model_dump()) for x in data.overrides], data.cost_links)
    except ValueError as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(exc)) from exc
    except DecimalException as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT,
                            detail="Слишком большая сумма или результат изменений. Уменьшите значения сценария.") from exc


@router.get("/management.xlsx")
def get_management_xlsx(f: Filter, db: DbSession, mode: Literal["fact", "plan", "plan_fact"] = "fact",
                        version_id: int | None = None, compare: CompareMode = None, costs: bool = False):
    data = _management(db, f, mode, version_id, compare, costs)
    parts = {"fact": [("fact", "факт")], "plan": [("plan", "план")],
             "plan_fact": [("plan", "план"), ("fact", "факт"), ("dev", "отклонение")]}[mode]
    columns = [xlsx.XlsxColumn("Код", 12), xlsx.XlsxColumn("Строка", 50)]
    for c in data.columns:
        columns += [xlsx.XlsxColumn(f"{c.title}: {title}" if mode == "plan_fact" else c.title, 15, True)
                    for _, title in parts]
        columns += extra_columns(c.title, bool(data.compare), data.revenue is not None)
    rows = []
    for r in data.rows:
        percent = r.value_format == "percent"  # в файле — проценты числом: 25,34
        values = [r.code, f"{r.title}, %" if percent else r.title]
        for c in data.columns:
            cell = [r.values.get(c.key, {}).get(part) for part, _ in parts]
            values += [(v * 100).quantize(Decimal("0.01")) if percent and v is not None else v for v in cell]
            if r.kind == "header" or percent:
                values += [None] * (2 * bool(data.compare) + (data.revenue is not None))
                continue
            fact = r.values.get(c.key, {}).get("fact")
            values += extra_cells(fact, (r.compare or {}).get(c.key) if data.compare else None,
                                  data.revenue.get(c.key) if data.revenue is not None else None)
        rows.append((r.level, values, r.kind != "article"))
    subtitle = _subtitle(db, f) + (f"; сравнение {data.compare_title}" if data.compare else "")
    content = xlsx.build("Управленческий отчёт", subtitle, columns, rows)
    return _xlsx(content, f"management_{f.date_from:%Y-%m-%d}_{f.date_to:%Y-%m-%d}.xlsx")


# --- План по методам на месяц (docs/TZ.md, раздел 31, «Детали 23.2») ---

METHOD_COLUMNS = [("norm", "1. Нормативный"), ("avg", "2. Средний"), ("fact", "3. Фактический"),
                  ("calc", "4. Расчётный"), ("cfo", "5. Снизу ЦФО"), ("executor", "6. Снизу ЦФУ"),
                  ("itog", "7. Сверху ИТОГ"), ("budget", "Бюджет"), ("diff", "Бюджет − ИТОГ")]


class MethodRowOut(BaseModel):
    key: str
    id: int
    code: str | None
    title: str
    kind: str
    level: int
    parent: str | None
    article_id: int | None
    method: str | None
    plan_kind: str | None = None
    itog_article_id: int | None = None  # ИТОГ строки правится (одна статья без подстатей)
    itog_manual: bool = False
    itog_source: str | None = None  # budget / norm…executor / manual / fixed (строка — одна статья)
    itog_fixed: bool = False
    itog_auto: bool = False  # ИТОГ сразу по колонке метода (расчётный, нормативный)
    # значение метода по ЦФО: {метод: [{cfo, amount}]} — подсказка при наведении (24.2)
    breakdown: dict[str, list[dict]] = {}
    note: str
    notes: dict[str, str] = {}  # пояснения по колонкам методов
    error: str
    values: dict[str, Decimal | None]


class MethodPlanOut(BaseModel):
    form_loaded: bool
    month: str
    version_id: int
    version_status: str = ""
    itog_scope: bool = True  # без фильтра юрлица и ЦФУ — ИТОГ показывается, правится и фиксируется
    fixed_at: dt.datetime | None = None  # план месяца зафиксирован (по ЦФО отчёта)
    fixed_by: str = ""
    columns: list[dict[str, str]]
    rows: list[MethodRowOut]


def _method_plan(db: Session, f: ReportFilter, month: str, version_id: int) -> MethodPlanOut:
    try:
        first = dt.date.fromisoformat(f"{month}-01")
    except ValueError:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Месяц — в виде ГГГГ-ММ") from None
    _check_version(db, f.organization_id, version_id)
    if not reports.version_plan_months(db, version_id, [month]):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail="Этот месяц не входит в бюджет выбранной версии")
    results = method_plan.build(db, f, version_id, first)
    cfo_names = dict(db.execute(select(Cfo.id, Cfo.name).where(Cfo.organization_id == f.organization_id)).all())

    def breakdown(r) -> dict[str, list[dict]]:
        out: dict[str, list[dict]] = {}
        for (method, cfo), amount in sorted(r.breakdown.items(), key=lambda x: -abs(x[1])):
            if amount:
                out.setdefault(method, []).append({"cfo": cfo_names.get(cfo, "без ЦФО") if cfo else "без ЦФО",
                                                   "amount": amount})
        return out

    rows = [MethodRowOut(key=f"row:{r.row.id}", id=r.row.id, code=r.row.code, title=r.row.name, kind=r.row.kind,
                         level=r.level, parent=r.parent, article_id=r.row.article_id, method=r.method,
                         plan_kind=r.plan_kind, itog_article_id=r.itog_article_id, itog_manual=r.itog_manual,
                         itog_source=r.itog_source, itog_fixed=r.itog_fixed, itog_auto=r.itog_auto, breakdown=breakdown(r),
                         note=r.note, notes=r.notes,
                         error=r.error, values=r.values) for r in results]
    out = MethodPlanOut(form_loaded=bool(results), month=month, version_id=version_id,
                        version_status=db.get(BudgetVersion, version_id).status,
                        itog_scope=method_plan.itog_scope_ok(f),
                        columns=[{"key": k, "title": t} for k, t in METHOD_COLUMNS], rows=rows)
    if out.itog_scope:
        last = db.execute(select(PlanItogEvent, User).join(User, User.id == PlanItogEvent.user_id).where(
            PlanItogEvent.version_id == version_id, PlanItogEvent.month == first.month,
            PlanItogEvent.action == "fix",
            PlanItogEvent.cfo_id.is_(None) if f.cfo_id is None else PlanItogEvent.cfo_id == f.cfo_id)
            .order_by(PlanItogEvent.id.desc()).limit(1)).first()
        if last:
            out.fixed_at, out.fixed_by = last[0].at, last[1].full_name or last[1].login
    return out


@router.get("/method-plan", response_model=MethodPlanOut)
def get_method_plan(f: Filter, db: DbSession, month: str, version_id: int):
    """Строки управленческой формы за месяц: колонки методов, ИТОГ, бюджет версии и отклонение. Период фильтра
    не используется — месяц задаётся отдельно."""
    return _method_plan(db, f, month, version_id)


@router.get("/method-plan.xlsx")
def get_method_plan_xlsx(f: Filter, db: DbSession, month: str, version_id: int):
    data = _method_plan(db, f, month, version_id)
    columns = [xlsx.XlsxColumn("Код", 12), xlsx.XlsxColumn("Строка", 50), xlsx.XlsxColumn("Метод", 16)]
    columns += [xlsx.XlsxColumn(c["title"], 15, True) for c in data.columns]
    rows = []
    for r in data.rows:
        rows.append((r.level, [r.code, r.title, PLAN_METHOD_TITLES.get(r.method or "", "")]
                     + [r.values.get(c["key"]) for c in data.columns], r.kind in ("header", "indicator")))
    content = xlsx.build(f"План по методам: {month}", _subtitle(db, f), columns, rows)
    return _xlsx(content, f"method_plan_{month}.xlsx")
