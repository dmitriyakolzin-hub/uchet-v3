"""Графики кредитов, займов и лизинга; ячейки плана из графика

docs/TZ.md, раздел 36, «Детали 28.1».

Revision ID: 0076
Revises: 0075
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0076'
down_revision: str | None = '0075'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

OLD = ['budget_version_id', 'plan_kind', 'plan_cfo_id', 'plan_executor_id', 'plan_project_id', 'article_id', 'op_date',
       'plan_auto']


def upgrade() -> None:
    op.create_table(
        'debt_schedules',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('organization_id', sa.BigInteger(), nullable=False),
        sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('kind', sa.String(10), nullable=False),
        sa.Column('name', sa.String(255), nullable=False),
        sa.Column('legal_entity_id', sa.BigInteger(), nullable=False),
        sa.Column('counterparty_id', sa.BigInteger(), nullable=True),
        sa.Column('contract_id', sa.BigInteger(), nullable=True),
        sa.Column('cfo_id', sa.BigInteger(), nullable=True),
        sa.Column('draw_article_id', sa.BigInteger(), nullable=True),
        sa.Column('principal_article_id', sa.BigInteger(), nullable=True),
        sa.Column('interest_article_id', sa.BigInteger(), nullable=True),
        sa.Column('pl_article_id', sa.BigInteger(), nullable=True),
        sa.Column('vat_rate', sa.Numeric(5, 2), nullable=True),
        sa.Column('note', sa.String(1000), server_default='', nullable=False),
        sa.CheckConstraint("kind IN ('loan', 'leasing')", name=op.f('ck_debt_schedules_kind')),
        sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_debt_schedules_organization_id_organizations'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['legal_entity_id'], ['legal_entities.id'], name=op.f('fk_debt_schedules_legal_entity_id_legal_entities'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['counterparty_id'], ['counterparties.id'], name=op.f('fk_debt_schedules_counterparty_id_counterparties'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['contract_id'], ['contracts.id'], name=op.f('fk_debt_schedules_contract_id_contracts'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['cfo_id'], ['cfos.id'], name=op.f('fk_debt_schedules_cfo_id_cfos'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['draw_article_id'], ['articles.id'], name=op.f('fk_debt_schedules_draw_article_id_articles'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['principal_article_id'], ['articles.id'], name=op.f('fk_debt_schedules_principal_article_id_articles'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['interest_article_id'], ['articles.id'], name=op.f('fk_debt_schedules_interest_article_id_articles'), ondelete='RESTRICT'),
        sa.ForeignKeyConstraint(['pl_article_id'], ['articles.id'], name=op.f('fk_debt_schedules_pl_article_id_articles'), ondelete='RESTRICT'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_debt_schedules')),
    )
    op.create_index(op.f('ix_debt_schedules_organization_id'), 'debt_schedules', ['organization_id'])
    op.create_table(
        'debt_schedule_lines',
        sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column('schedule_id', sa.BigInteger(), nullable=False),
        sa.Column('pay_date', sa.Date(), nullable=False),
        sa.Column('draw', sa.Numeric(18, 2), server_default='0', nullable=False),
        sa.Column('principal', sa.Numeric(18, 2), server_default='0', nullable=False),
        sa.Column('interest', sa.Numeric(18, 2), server_default='0', nullable=False),
        sa.CheckConstraint('draw >= 0 AND principal >= 0 AND interest >= 0', name=op.f('ck_debt_schedule_lines_amounts')),
        sa.ForeignKeyConstraint(['schedule_id'], ['debt_schedules.id'], name=op.f('fk_debt_schedule_lines_schedule_id_debt_schedules'), ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id', name=op.f('pk_debt_schedule_lines')),
        sa.UniqueConstraint('schedule_id', 'pay_date', name='uq_debt_schedule_lines_date'),
    )
    op.create_index(op.f('ix_debt_schedule_lines_schedule_id'), 'debt_schedule_lines', ['schedule_id'])
    op.add_column('operations', sa.Column('plan_debt_id', sa.BigInteger(), nullable=True))
    op.create_foreign_key(op.f('fk_operations_plan_debt_id_debt_schedules'), 'operations', 'debt_schedules',
                          ['plan_debt_id'], ['id'], ondelete='CASCADE')
    op.drop_index('uq_operations_plan_cell', table_name='operations')
    op.create_index('uq_operations_plan_cell', 'operations', OLD + ['plan_debt_id'], unique=True,
                    postgresql_nulls_not_distinct=True, postgresql_where=sa.text('budget_version_id IS NOT NULL'))


def downgrade() -> None:
    op.execute("DELETE FROM operations WHERE plan_debt_id IS NOT NULL")
    op.drop_index('uq_operations_plan_cell', table_name='operations')
    op.create_index('uq_operations_plan_cell', 'operations', OLD, unique=True,
                    postgresql_nulls_not_distinct=True, postgresql_where=sa.text('budget_version_id IS NOT NULL'))
    op.drop_constraint(op.f('fk_operations_plan_debt_id_debt_schedules'), 'operations', type_='foreignkey')
    op.drop_column('operations', 'plan_debt_id')
    op.drop_index(op.f('ix_debt_schedule_lines_schedule_id'), table_name='debt_schedule_lines')
    op.drop_table('debt_schedule_lines')
    op.drop_index(op.f('ix_debt_schedules_organization_id'), table_name='debt_schedules')
    op.drop_table('debt_schedules')
