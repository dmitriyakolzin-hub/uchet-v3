"""Имущество: количество в карточке, номера бухгалтерии / 1С / лизингодателя, год выпуска, поставщик; залоги

docs/TZ.md, раздел 38, «Детали 30.1».

Revision ID: 0079
Revises: 0078
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0079'
down_revision: str | None = '0078'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'asset_pledges',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('organization_id', sa.BigInteger(), nullable=False),
        sa.Column('counterparty_id', sa.BigInteger(), nullable=False),
        sa.Column('legal_entity_id', sa.BigInteger(), nullable=True),
        sa.Column('number', sa.String(100), nullable=False, server_default=''),
        sa.Column('pledge_date', sa.Date(), nullable=True),
        sa.Column('amount', sa.Numeric(18, 2), nullable=True),
        sa.Column('status', sa.String(10), nullable=False, server_default='active'),
        sa.Column('closed_on', sa.Date(), nullable=True),
        sa.Column('note', sa.String(2000), nullable=False, server_default=''),
        sa.Column('created_by', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("status IN ('proposed', 'active', 'closed')", name=op.f('ck_asset_pledges_status')),
        sa.CheckConstraint('amount IS NULL OR amount >= 0', name=op.f('ck_asset_pledges_amount')),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], ondelete='RESTRICT',
                                name=op.f('fk_asset_pledges_organization_id_organizations')),
        sa.ForeignKeyConstraint(['counterparty_id'], ['counterparties.id'], ondelete='RESTRICT',
                                name=op.f('fk_asset_pledges_counterparty_id_counterparties')),
        sa.ForeignKeyConstraint(['legal_entity_id'], ['legal_entities.id'], ondelete='RESTRICT',
                                name=op.f('fk_asset_pledges_legal_entity_id_legal_entities')),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL',
                                name=op.f('fk_asset_pledges_created_by_users')),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_asset_pledges')),
    )
    op.create_index(op.f('ix_asset_pledges_organization_id'), 'asset_pledges', ['organization_id'])

    op.add_column('asset_items', sa.Column('quantity', sa.BigInteger(), nullable=False, server_default='1'))
    op.add_column('asset_items', sa.Column('accounting_number', sa.String(50), nullable=False, server_default=''))
    op.add_column('asset_items', sa.Column('onec_number', sa.String(50), nullable=False, server_default=''))
    op.add_column('asset_items', sa.Column('lessor_number', sa.String(50), nullable=False, server_default=''))
    op.add_column('asset_items', sa.Column('year_made', sa.SmallInteger(), nullable=True))
    op.add_column('asset_items', sa.Column('supplier_id', sa.BigInteger(), nullable=True))
    op.add_column('asset_items', sa.Column('pledge_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_asset_items_supplier_id_counterparties'), 'asset_items', 'counterparties',
                          ['supplier_id'], ['id'], ondelete='SET NULL')
    op.create_foreign_key(op.f('fk_asset_items_pledge_id_asset_pledges'), 'asset_items', 'asset_pledges',
                          ['pledge_id'], ['id'], ondelete='SET NULL')
    op.create_index(op.f('ix_asset_items_pledge_id'), 'asset_items', ['pledge_id'])
    op.create_check_constraint(op.f('ck_asset_items_quantity'), 'asset_items', 'quantity >= 1')
    op.create_check_constraint(op.f('ck_asset_items_year_made'), 'asset_items',
                               'year_made IS NULL OR year_made BETWEEN 1900 AND 2100')


def downgrade() -> None:
    op.drop_constraint(op.f('ck_asset_items_year_made'), 'asset_items', type_='check')
    op.drop_constraint(op.f('ck_asset_items_quantity'), 'asset_items', type_='check')
    op.drop_index(op.f('ix_asset_items_pledge_id'), table_name='asset_items')
    op.drop_constraint(op.f('fk_asset_items_pledge_id_asset_pledges'), 'asset_items', type_='foreignkey')
    op.drop_constraint(op.f('fk_asset_items_supplier_id_counterparties'), 'asset_items', type_='foreignkey')
    for column in ('pledge_id', 'supplier_id', 'year_made', 'lessor_number', 'onec_number', 'accounting_number',
                   'quantity'):
        op.drop_column('asset_items', column)
    op.drop_index(op.f('ix_asset_pledges_organization_id'), table_name='asset_pledges')
    op.drop_table('asset_pledges')
