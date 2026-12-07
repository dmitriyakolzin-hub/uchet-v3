"""Графики кредитов, займов и лизинга (docs/TZ.md, раздел 36, «Детали 28.1»): строки графика закладываются в план
ДДС и ОПиУ версии бюджета."""

from datetime import date
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, ForeignKey, Identity, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base
from app.models.reference import OrgScoped

DEBT_KINDS = {"loan": "Кредит / займ", "leasing": "Лизинг"}


class DebtSchedule(OrgScoped, Base):
    """График платежей по кредиту, займу или лизингу."""

    __tablename__ = "debt_schedules"
    __table_args__ = (CheckConstraint("kind IN ('loan', 'leasing')", name="kind"),)

    kind: Mapped[str] = mapped_column(String(10))
    name: Mapped[str] = mapped_column(String(255))
    legal_entity_id: Mapped[int] = mapped_column(ForeignKey("legal_entities.id", ondelete="RESTRICT"))
    counterparty_id: Mapped[int | None] = mapped_column(ForeignKey("counterparties.id", ondelete="RESTRICT"))
    contract_id: Mapped[int | None] = mapped_column(ForeignKey("contracts.id", ondelete="RESTRICT"))
    cfo_id: Mapped[int | None] = mapped_column(ForeignKey("cfos.id", ondelete="RESTRICT"))  # ОПиУ; пусто — «Компания»
    # статьи: ДДС — получение, погашение (лизинговый платёж), проценты; ОПиУ — проценты (расход по лизингу)
    draw_article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="RESTRICT"))
    principal_article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="RESTRICT"))
    interest_article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="RESTRICT"))
    pl_article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="RESTRICT"))
    vat_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))  # лизинг: ОПиУ — платёж без НДС
    note: Mapped[str] = mapped_column(String(1000), default="", server_default="")
    # «учитывать в бюджетах» (docs/TZ.md, «Детали 33.2»): график сам закладывается во все черновики версий
    in_budget: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")

    lines: Mapped[list["DebtScheduleLine"]] = relationship(
        cascade="all, delete-orphan", order_by="DebtScheduleLine.pay_date", passive_deletes=True)


class DebtScheduleLine(Base):
    """Строка графика: дата, получение, основной долг (лизинговый платёж), проценты."""

    __tablename__ = "debt_schedule_lines"
    __table_args__ = (UniqueConstraint("schedule_id", "pay_date", name="uq_debt_schedule_lines_date"),
                      CheckConstraint("draw >= 0 AND principal >= 0 AND interest >= 0", name="amounts"))

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    schedule_id: Mapped[int] = mapped_column(ForeignKey("debt_schedules.id", ondelete="CASCADE"), index=True)
    pay_date: Mapped[date] = mapped_column(Date)
    draw: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"), server_default="0")
    principal: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"), server_default="0")
    interest: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"), server_default="0")
