"""Счета 08 «Вложения во внеоборотные активы» и 04 «Нематериальные активы»: обязательная аналитика «ЦФО» (docs/TZ.md, раздел 40, «Детали 33.1»)

ЦФУ на них становится доступен сам (необязательная аналитика там, где ведётся ЦФО). Субсчета получают ЦФО тоже.
Уже проведённые операции не меняются: ЦФО у них заполняется массовым изменением в журнале.

Revision ID: 0083
Revises: 0082
Create Date: 2026-12-07
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0083"
down_revision: str | None = "0082"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        INSERT INTO account_analytics (account_id, kind, position)
        SELECT a.id, 'cfo', COALESCE((SELECT max(position) FROM account_analytics WHERE account_id = a.id), 0) + 1
        FROM accounts a
        WHERE (a.code IN ('04', '08') OR a.code LIKE '04.%' OR a.code LIKE '08.%')
          AND NOT EXISTS (SELECT 1 FROM account_analytics x WHERE x.account_id = a.id AND x.kind = 'cfo')
        """
    )


def downgrade() -> None:
    op.execute(
        "DELETE FROM account_analytics WHERE kind = 'cfo' "
        "AND account_id IN (SELECT id FROM accounts WHERE code IN ('04', '08') OR code LIKE '04.%' OR code LIKE '08.%')"
    )
