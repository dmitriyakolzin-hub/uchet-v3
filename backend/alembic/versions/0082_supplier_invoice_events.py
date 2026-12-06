"""История ручных отметок «оплачено» у накладных поставщиков

docs/TZ.md, раздел 37, «Детали 29.8».

Revision ID: 0082
Revises: 0081
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0082'
down_revision: str | None = '0081'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'supplier_invoice_events',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('invoice_id', sa.BigInteger(), nullable=False),
        sa.Column('action', sa.String(length=20), nullable=False),
        sa.Column('details', sa.Text(), nullable=False, server_default=''),
        sa.Column('created_by', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("action IN ('marked', 'date', 'unmarked')", name=op.f('ck_supplier_invoice_events_action')),
        sa.ForeignKeyConstraint(['invoice_id'], ['supplier_invoices.id'],
                                name=op.f('fk_supplier_invoice_events_invoice_id_supplier_invoices'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'],
                                name=op.f('fk_supplier_invoice_events_created_by_users'), ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_supplier_invoice_events')),
    )
    op.create_index(op.f('ix_supplier_invoice_events_invoice_id'), 'supplier_invoice_events', ['invoice_id'])


def downgrade() -> None:
    op.drop_index(op.f('ix_supplier_invoice_events_invoice_id'), table_name='supplier_invoice_events')
    op.drop_table('supplier_invoice_events')
