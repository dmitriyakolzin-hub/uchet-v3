"""Бюджеты и их версии (docs/TZ.md, раздел 13). План — плановые операции версии (шаг 3.3)."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Numeric,
    SmallInteger,
    String,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base
from app.models.reference import OrgScoped

MONTH_NAMES = ["январь", "февраль", "март", "апрель", "май", "июнь", "июль", "август", "сентябрь",
               "октябрь", "ноябрь", "декабрь"]
QUARTERS = ["I", "II", "III", "IV"]


class Budget(Base):
    """Бюджет организации на период: год, квартал или месяц."""

    __tablename__ = "budgets"
    __table_args__ = (
        UniqueConstraint("organization_id", "kind", "year", "period", name="uq_budgets_organization_period"),
        CheckConstraint("kind IN ('year', 'quarter', 'month')", name="kind"),
        CheckConstraint(
            "(kind = 'year' AND period = 1) OR (kind = 'quarter' AND period BETWEEN 1 AND 4)"
            " OR (kind = 'month' AND period BETWEEN 1 AND 12)",
            name="period",
        ),
        CheckConstraint("year BETWEEN 2000 AND 2100", name="year"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="RESTRICT"), index=True)
    kind: Mapped[str] = mapped_column(String(10))
    year: Mapped[int] = mapped_column(SmallInteger)
    period: Mapped[int] = mapped_column(SmallInteger)  # год — 1, квартал — 1…4, месяц — 1…12
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())

    @property
    def months(self) -> list[int]:
        """Месяцы года, которые покрывает бюджет."""
        if self.kind == "year":
            return list(range(1, 13))
        if self.kind == "quarter":
            return [3 * self.period - 2, 3 * self.period - 1, 3 * self.period]
        return [self.period]

    @property
    def title(self) -> str:
        if self.kind == "year":
            return f"Бюджет {self.year}"
        if self.kind == "quarter":
            return f"Бюджет {QUARTERS[self.period - 1]} кв. {self.year}"
        return f"Бюджет {MONTH_NAMES[self.period - 1]} {self.year}"


class BudgetVersion(Base):
    """Версия бюджета: черновик → утверждена → архив. Утверждённая версия у бюджета одна."""

    __tablename__ = "budget_versions"
    __table_args__ = (
        UniqueConstraint("budget_id", "number", name="uq_budget_versions_budget_number"),
        CheckConstraint("status IN ('draft', 'approved', 'archived')", name="status"),
        Index("uq_budget_versions_one_approved", "budget_id", unique=True,
              postgresql_where=text("status = 'approved'")),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    budget_id: Mapped[int] = mapped_column(ForeignKey("budgets.id", ondelete="CASCADE"), index=True)
    number: Mapped[int] = mapped_column(SmallInteger)  # № версии внутри бюджета
    name: Mapped[str] = mapped_column(String(255), default="", server_default="")
    status: Mapped[str] = mapped_column(String(10), default="draft", server_default="draft")
    based_on_id: Mapped[int | None] = mapped_column(ForeignKey("budget_versions.id", ondelete="SET NULL"))
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class InvestmentProject(OrgScoped, Base):
    """Инвестпроект: объект вложений с лимитом на весь срок (docs/TZ.md, раздел 16, «Детали 6.3»)."""

    __tablename__ = "investment_projects"
    __table_args__ = (
        CheckConstraint("status IN ('planned', 'active', 'done')", name="status"),
        CheckConstraint("limit_amount >= 0", name="limit_amount"),
        CheckConstraint("parent_id IS NULL OR parent_id <> id", name="not_self_parent"),
        CheckConstraint("payment_lag_months BETWEEN 0 AND 24", name="payment_lag"),
        CheckConstraint("finish_on IS NULL OR start_on IS NULL OR finish_on >= start_on", name="dates"),
    )

    name: Mapped[str] = mapped_column(String(255))
    parent_id: Mapped[int | None] = mapped_column(
        ForeignKey("investment_projects.id", ondelete="RESTRICT"), index=True
    )
    funding_source: Mapped[str] = mapped_column(String(255), default="", server_default="")
    funding_party: Mapped[str] = mapped_column(String(255), default="", server_default="")
    cfo_id: Mapped[int] = mapped_column(ForeignKey("cfos.id", ondelete="RESTRICT"))
    executor_id: Mapped[int | None] = mapped_column(ForeignKey("executors.id", ondelete="RESTRICT"))
    start_on: Mapped[date | None] = mapped_column(Date)
    finish_on: Mapped[date | None] = mapped_column(Date)
    limit_amount: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=0, server_default="0")
    status: Mapped[str] = mapped_column(String(10), default="planned", server_default="planned")
    payment_lag_months: Mapped[int] = mapped_column(SmallInteger, default=0, server_default="0")


class BudgetCfoStatus(Base):
    """Состояние плана ЦФО в версии бюджета (docs/TZ.md, раздел 22): «план сдан» (12.2) и «утверждён» (12.5)."""

    __tablename__ = "budget_cfo_statuses"
    __table_args__ = (UniqueConstraint("version_id", "cfo_id", name="uq_budget_cfo_statuses_version_cfo"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("budget_versions.id", ondelete="CASCADE"), index=True)
    cfo_id: Mapped[int] = mapped_column(ForeignKey("cfos.id", ondelete="CASCADE"))
    submitted_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    submitted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    approved_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlanTarget(Base):
    """Цель вышестоящего ЦФО по статье ОПиУ на месяц (сверху вниз, docs/TZ.md, раздел 22, «Детали 12.3»).
    Сама в план не входит: план — у нижних ЦФО, куда цель распределена; цель — для сверки «цель / по низу»."""

    __tablename__ = "plan_targets"
    __table_args__ = (
        UniqueConstraint("version_id", "cfo_id", "article_id", "month", name="uq_plan_targets_cell"),
        CheckConstraint("month BETWEEN 1 AND 12", name="month"),
        CheckConstraint("amount > 0", name="amount"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("budget_versions.id", ondelete="CASCADE"), index=True)
    cfo_id: Mapped[int] = mapped_column(ForeignKey("cfos.id", ondelete="CASCADE"))
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"))
    month: Mapped[int] = mapped_column(SmallInteger)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlanChange(Base):
    """Правка плана после утверждения (docs/TZ.md, раздел 22, «Детали 12.5»): кто, когда, ячейка, было → стало."""

    __tablename__ = "plan_changes"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("budget_versions.id", ondelete="CASCADE"), index=True)
    kind: Mapped[str] = mapped_column(String(3))
    cfo_id: Mapped[int | None] = mapped_column(ForeignKey("cfos.id", ondelete="SET NULL"))
    executor_id: Mapped[int | None] = mapped_column(ForeignKey("executors.id", ondelete="SET NULL"))
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"))
    month: Mapped[int] = mapped_column(SmallInteger)
    old_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    new_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    changed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PlanItog(Base):
    """«Сверху ИТОГ» — утверждённая цифра статьи на месяц (цель), docs/TZ.md, раздел 31, «Детали 23.4».
    Ключ — версия, ЦФО отчёта (пусто — вся организация), статья без подстатей, месяц. manual — сумму поставил
    финансовый директор (иначе — по методу на момент фиксации); fixed_* — когда план зафиксирован."""

    __tablename__ = "plan_itogs"
    __table_args__ = (
        Index("uq_plan_itogs_cell", "version_id", "cfo_id", "article_id", "month", unique=True,
              postgresql_nulls_not_distinct=True),
        CheckConstraint("month BETWEEN 1 AND 12", name="month"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("budget_versions.id", ondelete="CASCADE"), index=True)
    cfo_id: Mapped[int | None] = mapped_column(ForeignKey("cfos.id", ondelete="CASCADE"))
    article_id: Mapped[int] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"))
    month: Mapped[int] = mapped_column(SmallInteger)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    manual: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    # откуда ИТОГ (24.4): колонка norm/avg/fact/calc/cfo/executor, manual — своя сумма; None — прежняя запись
    source: Mapped[str | None] = mapped_column(String(10))
    fixed_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    fixed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now())


class PlanItogEvent(Base):
    """История «Сверху ИТОГ»: правка суммы (edit), возврат к методу (reset), фиксация плана (fix)."""

    __tablename__ = "plan_itog_events"
    __table_args__ = (CheckConstraint("action IN ('edit', 'reset', 'fix')", name="action"),)

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    version_id: Mapped[int] = mapped_column(ForeignKey("budget_versions.id", ondelete="CASCADE"), index=True)
    cfo_id: Mapped[int | None] = mapped_column(ForeignKey("cfos.id", ondelete="CASCADE"))
    article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="CASCADE"))
    month: Mapped[int] = mapped_column(SmallInteger)
    action: Mapped[str] = mapped_column(String(10))
    old_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    new_amount: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))
    details: Mapped[str] = mapped_column(String(500), default="", server_default="")
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


VOLUME_KINDS = {"sale": "Продажа", "discount": "На дисконт", "waste": "Утиль"}


class PlanVolume(Base):
    """План объёмов (docs/TZ.md, раздел 29, «Детали 20.6»): точка (ЦФО торговли или дисконта) + товар + вид
    (продажа / на дисконт / утиль; у «на дисконт» — какой дисконт) + месяц → количество."""

    __tablename__ = "plan_volumes"
    __table_args__ = (
        Index("uq_plan_volumes_cell", "budget_version_id", "cfo_id", "nomenclature_id", "kind", "discount_cfo_id",
              "month", unique=True, postgresql_nulls_not_distinct=True),
        CheckConstraint("kind IN ('sale', 'discount', 'waste')", name="kind"),
        CheckConstraint("(kind = 'discount') = (discount_cfo_id IS NOT NULL)", name="discount_target"),
        CheckConstraint("month BETWEEN 1 AND 12", name="month"),
        CheckConstraint("quantity > 0", name="quantity"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    budget_version_id: Mapped[int] = mapped_column(ForeignKey("budget_versions.id", ondelete="CASCADE"), index=True)
    cfo_id: Mapped[int] = mapped_column(ForeignKey("cfos.id", ondelete="CASCADE"))
    nomenclature_id: Mapped[int] = mapped_column(ForeignKey("nomenclature.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(10))
    discount_cfo_id: Mapped[int | None] = mapped_column(ForeignKey("cfos.id", ondelete="CASCADE"))
    month: Mapped[int] = mapped_column(SmallInteger)
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 3))
