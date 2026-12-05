"""Накладные поставщиков: отметка «оплачено» без заявки на оплату

docs/TZ.md, раздел 37, «Детали 29.4».

Revision ID: 0078
Revises: 0077
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0078'
down_revision: str | None = '0077'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('supplier_invoices', sa.Column('paid_manually', sa.Numeric(18, 2), nullable=False,
                                                 server_default='0'))
    op.add_column('supplier_invoices', sa.Column('paid_manually_on', sa.Date(), nullable=True))
    op.add_column('supplier_invoices', sa.Column('paid_manually_by', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_supplier_invoices_paid_manually_by_users'), 'supplier_invoices', 'users',
                          ['paid_manually_by'], ['id'], ondelete='SET NULL')
    op.create_check_constraint(op.f('ck_supplier_invoices_paid_manually'), 'supplier_invoices',
                               'paid_manually >= 0 AND paid_manually <= amount')


def downgrade() -> None:
    op.drop_constraint(op.f('ck_supplier_invoices_paid_manually'), 'supplier_invoices', type_='check')
    op.drop_constraint(op.f('fk_supplier_invoices_paid_manually_by_users'), 'supplier_invoices', type_='foreignkey')
    op.drop_column('supplier_invoices', 'paid_manually_by')
    op.drop_column('supplier_invoices', 'paid_manually_on')
    op.drop_column('supplier_invoices', 'paid_manually')
