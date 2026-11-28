"""Штатное расписание (docs/TZ.md, раздел 33, «Детали 25.2»).

Должность — строка штатки в ЦФО (и, если нужно, в ЦФУ) со статьёй затрат. Условия — по месяцам (как история окладов):
количество ставок, оклад и надбавки в % к окладу действуют с месяца `valid_from` до следующих условий; 0 ставок —
должность сокращена. Сотрудник привязывается к должности (`employees.staff_position_id`); вакансии — ставки без людей.
Меняют финансовый директор и администратор, смотрят руководители ЦФО и ЦФУ по своей ветке.
"""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Date, DateTime, ForeignKey, Identity, Numeric, String,
                        UniqueConstraint, func)
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class StaffPosition(Base):
    __tablename__ = "staff_positions"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    cfo_id: Mapped[int] = mapped_column(ForeignKey("cfos.id", ondelete="RESTRICT"), index=True)
    executor_id: Mapped[int | None] = mapped_column(ForeignKey("executors.id", ondelete="SET NULL"))
    title: Mapped[str] = mapped_column(String(255))
    pl_item_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="SET NULL"))
    comment: Mapped[str] = mapped_column(String(500), default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now())


class StaffPositionTerm(Base):
    __tablename__ = "staff_position_terms"
    __table_args__ = (
        UniqueConstraint("position_id", "valid_from"),
        CheckConstraint("headcount >= 0", name="headcount"),
        CheckConstraint("salary >= 0", name="salary"),
        CheckConstraint("bonus_percent >= 0", name="bonus_percent"),
        CheckConstraint("EXTRACT(DAY FROM valid_from) = 1", name="valid_from_month"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    position_id: Mapped[int] = mapped_column(ForeignKey("staff_positions.id", ondelete="CASCADE"), index=True)
    valid_from: Mapped[date] = mapped_column(Date)  # 1-е число месяца
    headcount: Mapped[Decimal] = mapped_column(Numeric(7, 2))  # ставок
    salary: Mapped[Decimal] = mapped_column(Numeric(18, 2))  # оклад за ставку в месяц
    bonus_percent: Mapped[Decimal] = mapped_column(Numeric(7, 2), default=Decimal(0), server_default="0")
    updated_by: Mapped[int | None] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(),
                                                 onupdate=func.now())
