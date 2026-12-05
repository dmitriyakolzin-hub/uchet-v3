"""Объединение контрагентов: другие названия (из выгрузок) и история объединений

docs/TZ.md, раздел 37, «Детали 29.6».

Revision ID: 0081
Revises: 0080
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0081'
down_revision: str | None = '0080'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'counterparty_aliases',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('organization_id', sa.BigInteger(), nullable=False),
        sa.Column('counterparty_id', sa.BigInteger(), nullable=False),
        sa.Column('name', sa.String(500), nullable=False),
        sa.Column('norm', sa.String(500), nullable=False),
        sa.Column('created_by', sa.BigInteger(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'],
                                name=op.f('fk_counterparty_aliases_organization_id_organizations'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['counterparty_id'], ['counterparties.id'],
                                name=op.f('fk_counterparty_aliases_counterparty_id_counterparties'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], name=op.f('fk_counterparty_aliases_created_by_users'),
                                ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_counterparty_aliases')),
        sa.UniqueConstraint('organization_id', 'norm', name='uq_counterparty_aliases_norm'),
    )
    op.create_index(op.f('ix_counterparty_aliases_counterparty_id'), 'counterparty_aliases', ['counterparty_id'])
    op.create_table(
        'counterparty_merges',
        sa.Column('id', sa.BigInteger(), sa.Identity(), nullable=False),
        sa.Column('organization_id', sa.BigInteger(), nullable=False),
        sa.Column('target_id', sa.BigInteger(), nullable=True),
        sa.Column('target_name', sa.String(255), nullable=False),
        sa.Column('source_name', sa.String(255), nullable=False),
        sa.Column('source_inn', sa.String(12), nullable=True),
        sa.Column('action', sa.String(10), nullable=False),
        sa.Column('details', sa.Text(), server_default='', nullable=False),
        sa.Column('user_id', sa.BigInteger(), nullable=True),
        sa.Column('at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint("action IN ('merge', 'rename')", name=op.f('ck_counterparty_merges_action')),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'],
                                name=op.f('fk_counterparty_merges_organization_id_organizations'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['target_id'], ['counterparties.id'],
                                name=op.f('fk_counterparty_merges_target_id_counterparties'), ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['user_id'], ['users.id'], name=op.f('fk_counterparty_merges_user_id_users'),
                                ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_counterparty_merges')),
    )
    op.create_index(op.f('ix_counterparty_merges_organization_id'), 'counterparty_merges', ['organization_id'])


def downgrade() -> None:
    op.drop_index(op.f('ix_counterparty_merges_organization_id'), table_name='counterparty_merges')
    op.drop_table('counterparty_merges')
    op.drop_index(op.f('ix_counterparty_aliases_counterparty_id'), table_name='counterparty_aliases')
    op.drop_table('counterparty_aliases')
