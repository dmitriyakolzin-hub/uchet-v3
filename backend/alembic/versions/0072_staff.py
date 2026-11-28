"""Штатное расписание: должности, условия по месяцам, ЦФУ и должность у сотрудника

docs/TZ.md, раздел 33, «Детали 25.2».

Revision ID: 0072
Revises: 0071
Create Date: 2026-11-28
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0072'
down_revision: str | None = '0071'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table('staff_positions',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('organization_id', sa.BigInteger(), nullable=False),
    sa.Column('cfo_id', sa.BigInteger(), nullable=False),
    sa.Column('executor_id', sa.BigInteger(), nullable=True),
    sa.Column('title', sa.String(length=255), nullable=False),
    sa.Column('pl_item_id', sa.BigInteger(), nullable=True),
    sa.Column('comment', sa.String(length=500), server_default='', nullable=False),
    sa.Column('is_active', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('updated_by', sa.BigInteger(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.ForeignKeyConstraint(['cfo_id'], ['cfos.id'], name=op.f('fk_staff_positions_cfo_id_cfos'), ondelete='RESTRICT'),
    sa.ForeignKeyConstraint(['executor_id'], ['executors.id'], name=op.f('fk_staff_positions_executor_id_executors'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['organization_id'], ['organizations.id'], name=op.f('fk_staff_positions_organization_id_organizations'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['pl_item_id'], ['articles.id'], name=op.f('fk_staff_positions_pl_item_id_articles'), ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['updated_by'], ['users.id'], name=op.f('fk_staff_positions_updated_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staff_positions'))
    )
    op.create_index(op.f('ix_staff_positions_cfo_id'), 'staff_positions', ['cfo_id'], unique=False)
    op.create_index(op.f('ix_staff_positions_organization_id'), 'staff_positions', ['organization_id'], unique=False)
    op.create_table('staff_position_terms',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('position_id', sa.BigInteger(), nullable=False),
    sa.Column('valid_from', sa.Date(), nullable=False),
    sa.Column('headcount', sa.Numeric(precision=7, scale=2), nullable=False),
    sa.Column('salary', sa.Numeric(precision=18, scale=2), nullable=False),
    sa.Column('bonus_percent', sa.Numeric(precision=7, scale=2), server_default='0', nullable=False),
    sa.Column('updated_by', sa.BigInteger(), nullable=True),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('EXTRACT(DAY FROM valid_from) = 1', name=op.f('ck_staff_position_terms_valid_from_month')),
    sa.CheckConstraint('bonus_percent >= 0', name=op.f('ck_staff_position_terms_bonus_percent')),
    sa.CheckConstraint('headcount >= 0', name=op.f('ck_staff_position_terms_headcount')),
    sa.CheckConstraint('salary >= 0', name=op.f('ck_staff_position_terms_salary')),
    sa.ForeignKeyConstraint(['position_id'], ['staff_positions.id'], name=op.f('fk_staff_position_terms_position_id_staff_positions'), ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['updated_by'], ['users.id'], name=op.f('fk_staff_position_terms_updated_by_users'), ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_staff_position_terms')),
    sa.UniqueConstraint('position_id', 'valid_from', name=op.f('uq_staff_position_terms_position_id'))
    )
    op.create_index(op.f('ix_staff_position_terms_position_id'), 'staff_position_terms', ['position_id'], unique=False)
    op.add_column('employees', sa.Column('executor_id', sa.BigInteger(), nullable=True))
    op.add_column('employees', sa.Column('staff_position_id', sa.BigInteger(), nullable=True))
    op.create_index(op.f('ix_employees_staff_position_id'), 'employees', ['staff_position_id'], unique=False)
    op.create_foreign_key(op.f('fk_employees_staff_position_id_staff_positions'), 'employees', 'staff_positions', ['staff_position_id'], ['id'], ondelete='SET NULL')
    op.create_foreign_key(op.f('fk_employees_executor_id_executors'), 'employees', 'executors', ['executor_id'], ['id'], ondelete='SET NULL')


def downgrade() -> None:
    op.drop_constraint(op.f('fk_employees_executor_id_executors'), 'employees', type_='foreignkey')
    op.drop_constraint(op.f('fk_employees_staff_position_id_staff_positions'), 'employees', type_='foreignkey')
    op.drop_index(op.f('ix_employees_staff_position_id'), table_name='employees')
    op.drop_column('employees', 'staff_position_id')
    op.drop_column('employees', 'executor_id')
    op.drop_index(op.f('ix_staff_position_terms_position_id'), table_name='staff_position_terms')
    op.drop_table('staff_position_terms')
    op.drop_index(op.f('ix_staff_positions_organization_id'), table_name='staff_positions')
    op.drop_index(op.f('ix_staff_positions_cfo_id'), table_name='staff_positions')
    op.drop_table('staff_positions')
