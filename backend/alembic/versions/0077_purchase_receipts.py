"""Приходные накладные поставщиков

docs/TZ.md, раздел 37, «Детали 29.1».

Revision ID: 0077
Revises: 0076
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0077'
down_revision: str | None = '0076'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'purchase_receipts',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('organization_id', sa.BigInteger(), nullable=False),
        sa.Column('legal_entity_id', sa.BigInteger(), nullable=False),
        sa.Column('counterparty_id', sa.BigInteger(), nullable=False),
        sa.Column('number', sa.String(50), nullable=False),
        sa.Column('doc_date', sa.Date(), nullable=False),
        sa.Column('in_number', sa.String(50), nullable=True),
        sa.Column('in_date', sa.Date(), nullable=True),
        sa.Column('tax_invoice', sa.String(50), nullable=True),
        sa.Column('amount', sa.Numeric(18, 2), nullable=False),
        sa.Column('vat', sa.Numeric(18, 2), nullable=False),
        sa.Column('content_hash', sa.String(64), nullable=False),
        sa.Column('supplier_invoice_id', sa.BigInteger(), nullable=True),
        sa.Column('operation_id', sa.BigInteger(), nullable=True),
        sa.Column('created_by', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_purchase_receipts_organization_id_organizations'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['legal_entity_id'], ['legal_entities.id'], name=op.f('fk_purchase_receipts_legal_entity_id_legal_entities'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['counterparty_id'], ['counterparties.id'], name=op.f('fk_purchase_receipts_counterparty_id_counterparties'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['supplier_invoice_id'], ['supplier_invoices.id'], name=op.f('fk_purchase_receipts_supplier_invoice_id_supplier_invoices'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['operation_id'], ['operations.id'], name=op.f('fk_purchase_receipts_operation_id_operations'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], name=op.f('fk_purchase_receipts_created_by_users'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_purchase_receipts')),
        sa.UniqueConstraint('legal_entity_id', 'counterparty_id', 'number', 'doc_date', name='uq_purchase_receipts_document'),
    )
    op.create_index('ix_purchase_receipts_organization_date', 'purchase_receipts', ['organization_id', 'doc_date'])
    op.create_index(op.f('ix_purchase_receipts_counterparty_id'), 'purchase_receipts', ['counterparty_id'])
    op.create_table(
        'purchase_receipt_lines',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('receipt_id', sa.BigInteger(), nullable=False),
        sa.Column('line_no', sa.Integer(), nullable=False),
        sa.Column('nomenclature_id', sa.BigInteger(), nullable=False),
        sa.Column('warehouse_id', sa.BigInteger(), nullable=False),
        sa.Column('quantity', sa.Numeric(18, 3), nullable=False),
        sa.Column('amount', sa.Numeric(18, 2), nullable=False),
        sa.Column('vat', sa.Numeric(18, 2), nullable=False),
        sa.Column('vat_rate', sa.Numeric(5, 2), nullable=True),
        sa.Column('price', sa.Numeric(18, 4), nullable=True),
        sa.Column('file_price', sa.Numeric(18, 2), nullable=True),
        sa.Column('supplier_item', sa.String(255), nullable=True),
        sa.Column('tare', sa.String(100), nullable=True),
        sa.Column('tare_quantity', sa.Numeric(18, 3), nullable=True),
        sa.ForeignKeyConstraint(['receipt_id'], ['purchase_receipts.id'], name=op.f('fk_purchase_receipt_lines_receipt_id_purchase_receipts'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['nomenclature_id'], ['nomenclature.id'], name=op.f('fk_purchase_receipt_lines_nomenclature_id_nomenclature'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['warehouse_id'], ['warehouses.id'], name=op.f('fk_purchase_receipt_lines_warehouse_id_warehouses'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_purchase_receipt_lines')),
    )
    op.create_index(op.f('ix_purchase_receipt_lines_receipt_id'), 'purchase_receipt_lines', ['receipt_id'])
    op.create_index(op.f('ix_purchase_receipt_lines_nomenclature_id'), 'purchase_receipt_lines', ['nomenclature_id'])


def downgrade() -> None:
    op.drop_table('purchase_receipt_lines')
    op.drop_table('purchase_receipts')
