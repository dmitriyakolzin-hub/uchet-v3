"""Строки управленческой формы: проценты, накопительный итог, свои показатели

docs/TZ.md, раздел 35, «Детали 27.1».

Revision ID: 0074
Revises: 0073
Create Date: 2026-12-02
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0074'
down_revision: str | None = '0073'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('report_form_rows', sa.Column('value_format', sa.String(10), server_default='money', nullable=False))
    op.create_check_constraint(op.f('ck_report_form_rows_value_format'), 'report_form_rows',
                               "value_format IN ('money', 'percent')")
    op.add_column('report_form_rows', sa.Column('cumulative', sa.Boolean(), server_default='false', nullable=False))
    op.add_column('report_form_rows', sa.Column('opening', sa.Numeric(18, 2), server_default='0', nullable=False))
    op.add_column('report_form_rows', sa.Column('opening_from', sa.Date(), nullable=True))
    op.add_column('report_form_rows', sa.Column('added', sa.Boolean(), server_default='false', nullable=False))
    op.add_column('report_form_rows', sa.Column('after_code', sa.String(30), nullable=True))


def downgrade() -> None:
    op.execute("DELETE FROM report_form_rows WHERE added")
    for column in ('after_code', 'added', 'opening_from', 'opening', 'cumulative'):
        op.drop_column('report_form_rows', column)
    op.drop_constraint(op.f('ck_report_form_rows_value_format'), 'report_form_rows', type_='check')
    op.drop_column('report_form_rows', 'value_format')
