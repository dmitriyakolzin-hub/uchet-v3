"""Плановые оплаты по датам для заявок на имущество."""
import sqlalchemy as sa
from alembic import op

revision = "0087"
down_revision = "0086"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table("asset_request_payment_plans",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("request_id", sa.BigInteger(), sa.ForeignKey("asset_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("pay_date", sa.Date(), nullable=False),
        sa.Column("amount", sa.Numeric(18, 2), nullable=False),
        sa.Column("comment", sa.String(1000), nullable=False, server_default=""),
        sa.Column("payment_request_id", sa.BigInteger(), sa.ForeignKey("payment_requests.id", ondelete="SET NULL")),
        sa.UniqueConstraint("payment_request_id", name=op.f("uq_asset_request_payment_plans_payment_request_id")),
        sa.CheckConstraint("amount > 0", name=op.f("ck_asset_request_payment_plans_amount")))
    op.create_index(op.f("ix_asset_request_payment_plans_request_id"), "asset_request_payment_plans", ["request_id"])
    op.execute("""
        INSERT INTO asset_request_payment_plans (request_id, pay_date, amount, payment_request_id)
        SELECT p.asset_request_id, p.pay_date, p.amount, p.id FROM payment_requests p
        JOIN asset_requests r ON r.id = p.asset_request_id
        WHERE r.purchase_kind <> 'leasing' AND p.amount > 0 AND p.pay_date IS NOT NULL
    """)


def downgrade():
    op.drop_table("asset_request_payment_plans")
