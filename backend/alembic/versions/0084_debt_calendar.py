"""Графики кредитов и лизинга → платёжный календарь и бюджеты (docs/TZ.md, раздел 36, «Детали 33.2»)

debt_schedules.in_budget — «учитывать в бюджетах»: график сам закладывается во все черновики версий бюджета.
contract_payments.debt_schedule_id / debt_part — периодический платёж из графика (principal, interest, payment).

Revision ID: 0084
Revises: 0083
Create Date: 2026-12-07
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0084"
down_revision: str | None = "0083"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("debt_schedules", sa.Column("in_budget", sa.Boolean(), server_default="false", nullable=False))
    op.add_column("contract_payments", sa.Column("debt_schedule_id", sa.BigInteger(), nullable=True))
    op.add_column("contract_payments", sa.Column("debt_part", sa.String(length=10), nullable=True))
    op.create_foreign_key(op.f("fk_contract_payments_debt_schedule_id_debt_schedules"), "contract_payments",
                          "debt_schedules", ["debt_schedule_id"], ["id"], ondelete="CASCADE")
    op.create_index(op.f("ix_contract_payments_debt_schedule_id"), "contract_payments", ["debt_schedule_id"])
    op.create_check_constraint(op.f("ck_contract_payments_debt_part"), "contract_payments",
                               "debt_part IS NULL OR debt_part IN ('principal', 'interest', 'payment')")


def downgrade() -> None:
    op.drop_constraint(op.f("ck_contract_payments_debt_part"), "contract_payments", type_="check")
    op.drop_index(op.f("ix_contract_payments_debt_schedule_id"), table_name="contract_payments")
    op.drop_constraint(op.f("fk_contract_payments_debt_schedule_id_debt_schedules"), "contract_payments",
                       type_="foreignkey")
    op.drop_column("contract_payments", "debt_part")
    op.drop_column("contract_payments", "debt_schedule_id")
    op.drop_column("debt_schedules", "in_budget")
