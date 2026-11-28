"""Дашборд (docs/TZ.md, раздел 34). Фильтры и права — как у отчётов (report_filter): руководитель ЦФО видит свою
ветку, руководитель ЦФУ — свой ЦФУ (решение владельца 2 а). Расшифровка цифр — /reports/lines."""

import datetime as dt
from decimal import Decimal

from fastapi import APIRouter, HTTPException, status
from pydantic import BaseModel

from app.api.access import cfo_scope, executor_scope, get_organization_for, org_permissions
from app.api.deps import CurrentUser, DbSession
from app.api.reports import Filter
from app.core.permissions import Perm
from app.models import Organization
from app.services import anomalies, dashboard

router = APIRouter(prefix="/api", tags=["Дашборд"])


class SourceOut(BaseModel):
    kind: str
    ref_id: int | None
    name: str
    balance: Decimal


class PointOut(BaseModel):
    date: dt.date
    balance: Decimal


class MonthOut(BaseModel):
    month: str
    inflow: Decimal
    outflow: Decimal
    net: Decimal


class MoneyOut(BaseModel):
    as_of: dt.date
    total: Decimal
    sources: list[SourceOut]
    daily: list[PointOut]
    months: list[MonthOut]
    forecast: list[PointOut]
    first_gap: PointOut | None
    forecast_note: str
    money_account_ids: list[int]


@router.get("/organizations/{organization_id}/dashboard/money", response_model=MoneyOut)
def get_money(organization_id: int, f: Filter, user: CurrentUser, db: DbSession):
    """Деньги: остатки по счетам и кассам, остаток по дням за период, поступления и выплаты за 12 месяцев,
    прогноз на 30 дней из платёжного календаря (не для руководителей ЦФО и ЦФУ — календарь им недоступен)."""
    restricted = cfo_scope(db, user, organization_id) is not None or executor_scope(db, user, organization_id) is not None
    m = dashboard.money(db, f, forecast=not restricted)
    return MoneyOut(
        as_of=m.as_of, total=m.total,
        sources=[SourceOut(kind=s.kind, ref_id=s.ref_id, name=s.name, balance=s.balance) for s in m.sources],
        daily=[PointOut(date=d, balance=b) for d, b in m.daily],
        months=[MonthOut(month=x.month, inflow=x.inflow, outflow=x.outflow, net=x.net) for x in m.months],
        forecast=[PointOut(date=d, balance=b) for d, b in m.forecast],
        first_gap=PointOut(date=m.first_gap[0], balance=m.first_gap[1]) if m.first_gap else None,
        forecast_note=m.forecast_note, money_account_ids=m.money_account_ids)


class ShareOut(BaseModel):
    key: str
    title: str
    amount: Decimal
    ref_id: int | None


class BudgetOut(BaseModel):
    article_id: int
    title: str
    plan: Decimal
    fact: Decimal
    pct: Decimal | None


class CostsOut(BaseModel):
    months: list[dict]
    sections: list[dict]
    total: Decimal
    top: list[ShareOut]
    by_cfo: list[ShareOut]
    budget: list[BudgetOut]
    cfo_root: int | None
    reformation_ids: list[int]


@router.get("/organizations/{organization_id}/dashboard/costs", response_model=CostsOut)
def get_costs(organization_id: int, f: Filter, db: DbSession):
    """Расходы ОПиУ: по месяцам (12 по концу периода) и разделам, крупнейшие статьи и ЦФО за период,
    исполнение бюджета по статьям расходов (актуальный утверждённый бюджет)."""
    c = dashboard.costs(db, f)
    return CostsOut(
        months=c.months, sections=[{"key": k, "title": t} for k, t in c.sections], total=c.total,
        top=[ShareOut(key=s.key, title=s.title, amount=s.amount, ref_id=s.ref_id) for s in c.top],
        by_cfo=[ShareOut(key=s.key, title=s.title, amount=s.amount, ref_id=s.ref_id) for s in c.by_cfo],
        budget=[BudgetOut(article_id=b.article_id, title=b.title, plan=b.plan, fact=b.fact, pct=b.pct) for b in c.budget],
        cfo_root=c.cfo_root, reformation_ids=c.reformation_ids)


# --- Аномалии (шаг 26.3) ---

class AnomalyOut(BaseModel):
    kind: str
    title: str
    detail: str
    amount: Decimal
    date: dt.date | None
    operation_ids: list[int]
    operation_numbers: list[int]
    drill: dict | None


class ThresholdOut(BaseModel):
    key: str
    title: str
    value: int
    default: int


class AnomaliesOut(BaseModel):
    kinds: list[dict]  # [{key, title, count}]
    items: list[AnomalyOut]
    settings: list[ThresholdOut]
    can_edit: bool
    reformation_ids: list[int]


def _thresholds(values: dict[str, int]) -> list[ThresholdOut]:
    return [ThresholdOut(key=k, title=anomalies.TITLES[k], value=values[k], default=d)
            for k, d in anomalies.DEFAULTS.items()]


@router.get("/organizations/{organization_id}/dashboard/anomalies", response_model=AnomaliesOut)
def get_anomalies(organization_id: int, f: Filter, user: CurrentUser, db: DbSession):
    """Аномалии по фильтрам дашборда; пороги — стандартные или заданные финансовым директором."""
    org = db.get(Organization, organization_id)
    r = anomalies.build(db, f, org)
    reformation = dashboard.reformation_ids(db)
    return AnomaliesOut(
        kinds=[{"key": k, "title": t, "count": r.counts[k]} for k, t in anomalies.KINDS.items()],
        items=[AnomalyOut(**a.__dict__) for a in r.items], settings=_thresholds(r.settings),
        can_edit=Perm.SUPERVISE in org_permissions(db, user, organization_id), reformation_ids=reformation)


@router.put("/organizations/{organization_id}/anomaly-settings", response_model=list[ThresholdOut])
def put_anomaly_settings(organization_id: int, body: dict[str, int], user: CurrentUser, db: DbSession):
    """Пороги аномалий (право руководить бюджетом — финансовый директор); значение, равное стандартному, не хранится."""
    org = get_organization_for(db, user, organization_id, Perm.SUPERVISE)
    try:
        values = anomalies.validate(body)
    except ValueError as err:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, detail=str(err)) from err
    stored = {**(org.anomaly_settings or {}), **values}
    stored = {k: v for k, v in stored.items() if k in anomalies.DEFAULTS and v != anomalies.DEFAULTS[k]}
    org.anomaly_settings = stored or None
    db.commit()
    return _thresholds(anomalies.settings(org))
