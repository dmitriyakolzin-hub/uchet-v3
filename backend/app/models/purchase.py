"""Приходные накладные поставщиков (docs/TZ.md, раздел 37, «Детали 29.1»): загружаются из Excel учётной программы,
строка — товар. По накладной — операция журнала (Дт 10/41 — Кт 60.01) и накладная в реестре платёжного календаря."""

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base


class PurchaseReceipt(Base):
    """Шапка приходной накладной. Документ — наш номер + дата + поставщик (номера у разных поставщиков совпадают)."""

    __tablename__ = "purchase_receipts"
    __table_args__ = (
        UniqueConstraint("legal_entity_id", "counterparty_id", "number", "doc_date", name="uq_purchase_receipts_document"),
        Index("ix_purchase_receipts_organization_date", "organization_id", "doc_date"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    organization_id: Mapped[int] = mapped_column(ForeignKey("organizations.id", ondelete="RESTRICT"))
    legal_entity_id: Mapped[int] = mapped_column(ForeignKey("legal_entities.id", ondelete="RESTRICT"))
    counterparty_id: Mapped[int] = mapped_column(ForeignKey("counterparties.id", ondelete="RESTRICT"), index=True)
    number: Mapped[str] = mapped_column(String(50))
    doc_date: Mapped[date] = mapped_column(Date)
    in_number: Mapped[str | None] = mapped_column(String(50))  # входящий номер поставщика
    in_date: Mapped[date | None] = mapped_column(Date)
    tax_invoice: Mapped[str | None] = mapped_column(String(50))  # счёт-фактура
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    vat: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    content_hash: Mapped[str] = mapped_column(String(64))  # повторная загрузка: изменилась ли накладная
    supplier_invoice_id: Mapped[int | None] = mapped_column(ForeignKey("supplier_invoices.id", ondelete="SET NULL"))
    operation_id: Mapped[int | None] = mapped_column(ForeignKey("operations.id", ondelete="SET NULL"))
    created_by: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="RESTRICT"))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    lines: Mapped[list["PurchaseReceiptLine"]] = relationship(
        back_populates="receipt", cascade="all, delete-orphan", order_by="PurchaseReceiptLine.line_no")


class PurchaseReceiptLine(Base):
    """Строка накладной. price — цена за единицу измерения товара (сумма ÷ количество): в файле цена бывает за тару."""

    __tablename__ = "purchase_receipt_lines"

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    receipt_id: Mapped[int] = mapped_column(ForeignKey("purchase_receipts.id", ondelete="CASCADE"), index=True)
    line_no: Mapped[int] = mapped_column(Integer)
    nomenclature_id: Mapped[int] = mapped_column(ForeignKey("nomenclature.id", ondelete="RESTRICT"), index=True)
    warehouse_id: Mapped[int] = mapped_column(ForeignKey("warehouses.id", ondelete="RESTRICT"))
    quantity: Mapped[Decimal] = mapped_column(Numeric(18, 3))
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 2))  # с НДС
    vat: Mapped[Decimal] = mapped_column(Numeric(18, 2))
    vat_rate: Mapped[Decimal | None] = mapped_column(Numeric(5, 2))
    price: Mapped[Decimal | None] = mapped_column(Numeric(18, 4))  # сумма ÷ количество; нулевая сумма — пусто
    file_price: Mapped[Decimal | None] = mapped_column(Numeric(18, 2))  # «Цена с НДС» из файла (может быть за тару)
    supplier_item: Mapped[str | None] = mapped_column(String(255))
    tare: Mapped[str | None] = mapped_column(String(100))
    tare_quantity: Mapped[Decimal | None] = mapped_column(Numeric(18, 3))

    receipt: Mapped[PurchaseReceipt] = relationship(back_populates="lines")
