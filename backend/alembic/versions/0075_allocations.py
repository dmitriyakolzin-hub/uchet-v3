"""Распределения в закрытии периода: правила и выполнения

docs/TZ.md, раздел 35, «Детали 27.3».

Revision ID: 0075
Revises: 0074
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0075'
down_revision: str | None = '0074'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'allocation_rules',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('organization_id', sa.BigInteger(), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('name', sa.String(255), nullable=False),
        sa.Column('method', sa.String(10), nullable=False),
        sa.Column('percent', sa.Numeric(9, 4), nullable=True),
        sa.Column('base_article_ids', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('article_id', sa.BigInteger(), nullable=False),
        sa.Column('debit_account_id', sa.BigInteger(), nullable=True),
        sa.Column('credit_account_id', sa.BigInteger(), nullable=False),
        sa.Column('credit_counterparty_id', sa.BigInteger(), nullable=True),
        sa.CheckConstraint("method IN ('share', 'percent')", name=op.f('ck_allocation_rules_method')),
        sa.CheckConstraint("method = 'share' OR percent IS NOT NULL", name=op.f('ck_allocation_rules_percent')),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_allocation_rules_organization_id_organizations'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['article_id'], ['articles.id'], name=op.f('fk_allocation_rules_article_id_articles'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['debit_account_id'], ['accounts.id'], name=op.f('fk_allocation_rules_debit_account_id_accounts'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['credit_account_id'], ['accounts.id'], name=op.f('fk_allocation_rules_credit_account_id_accounts'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['credit_counterparty_id'], ['counterparties.id'], name=op.f('fk_allocation_rules_credit_counterparty_id_counterparties'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_allocation_rules')),
    )
    op.create_index(op.f('ix_allocation_rules_organization_id'), 'allocation_rules', ['organization_id'])
    op.create_table(
        'allocation_runs',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('rule_id', sa.BigInteger(), nullable=False),
        sa.Column('legal_entity_id', sa.BigInteger(), nullable=False),
        sa.Column('year', sa.SmallInteger(), nullable=False),
        sa.Column('month', sa.SmallInteger(), nullable=False),
        sa.Column('part', sa.SmallInteger(), server_default='0', nullable=False),
        sa.Column('amount', sa.Numeric(18, 2), nullable=False),
        sa.Column('operation_id', sa.BigInteger(), nullable=False),
        sa.Column('created_by', sa.BigInteger(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.CheckConstraint('month BETWEEN 1 AND 12', name=op.f('ck_allocation_runs_month')),
        sa.ForeignKeyConstraint(['rule_id'], ['allocation_rules.id'], name=op.f('fk_allocation_runs_rule_id_allocation_rules'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['legal_entity_id'], ['legal_entities.id'], name=op.f('fk_allocation_runs_legal_entity_id_legal_entities'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['operation_id'], ['operations.id'], name=op.f('fk_allocation_runs_operation_id_operations'), ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['created_by'], ['users.id'], name=op.f('fk_allocation_runs_created_by_users'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_allocation_runs')),
        sa.UniqueConstraint('rule_id', 'legal_entity_id', 'year', 'month', 'part', name='uq_allocation_runs_rule_entity_month'),
    )
    op.create_index(op.f('ix_allocation_runs_rule_id'), 'allocation_runs', ['rule_id'])


def downgrade() -> None:
    op.drop_index(op.f('ix_allocation_runs_rule_id'), table_name='allocation_runs')
    op.drop_table('allocation_runs')
    op.drop_index(op.f('ix_allocation_rules_organization_id'), table_name='allocation_rules')
    op.drop_table('allocation_rules')
