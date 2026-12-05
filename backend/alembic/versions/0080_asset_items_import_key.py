"""Имущество: ключ строки общего списка — повторная загрузка не задваивает карточки

docs/TZ.md, раздел 38, «Детали 30.2».

Revision ID: 0080
Revises: 0079
Create Date: 2026-12-05
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0080'
down_revision: str | None = '0079'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('asset_items', sa.Column('import_key', sa.String(80), nullable=True))
    op.create_index('uq_asset_items_import_key', 'asset_items', ['organization_id', 'import_key'], unique=True,
                    postgresql_where=sa.text('import_key IS NOT NULL'))


def downgrade() -> None:
    op.drop_index('uq_asset_items_import_key', table_name='asset_items')
    op.drop_column('asset_items', 'import_key')
