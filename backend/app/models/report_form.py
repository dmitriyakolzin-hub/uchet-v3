"""Форма управленческого отчёта организации (docs/TZ.md, раздел 19, «Детали 9.4»): строки загруженного справочника."""

import datetime as dt
from decimal import Decimal

from sqlalchemy import BigInteger, Boolean, CheckConstraint, Date, ForeignKey, Identity, Integer, Numeric, String
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class ReportFormRow(Base):
    """Строка формы: заголовок раздела, статья (сумма по статье с подстатьями) или показатель (формула по кодам)."""

    __tablename__ = "report_form_rows"
    __table_args__ = (CheckConstraint("kind IN ('header', 'article', 'indicator')", name="kind"),
                      CheckConstraint("value_format IN ('money', 'percent')", name="value_format"))

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="CASCADE"), index=True)
    position: Mapped[int] = mapped_column(Integer)
    code: Mapped[str | None] = mapped_column(String(30))  # без точки в конце: «2.6.13.1»
    name: Mapped[str] = mapped_column(String(255))
    kind: Mapped[str] = mapped_column(String(10))
    article_id: Mapped[int | None] = mapped_column(ForeignKey("articles.id", ondelete="SET NULL"))
    formula: Mapped[str] = mapped_column(String(500), default="", server_default="")
    invert: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")  # обратный знак
    note: Mapped[str] = mapped_column(String(100), default="", server_default="")
    # 27.1: показатель в процентах (формула — доля, «1» = 100 %), накопительный итог с начального значения,
    # свой показатель (добавлен в отчёте, не из файла; при повторной загрузке встаёт после строки after_code)
    value_format: Mapped[str] = mapped_column(String(10), default="money", server_default="money")
    cumulative: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    opening: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"), server_default="0")
    opening_from: Mapped[dt.date | None] = mapped_column(Date)  # с какого месяца копится; пусто — с января года отчёта
    added: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    after_code: Mapped[str | None] = mapped_column(String(30))
