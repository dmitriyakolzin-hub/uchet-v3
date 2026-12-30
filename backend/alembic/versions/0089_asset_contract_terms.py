"""Общие условия лизинга и разовые платежи по договору."""
import sqlalchemy as sa
from alembic import op

revision = "0089"
down_revision = "0088"
branch_labels = None
depends_on = None


def upgrade():
    for field in ("lease_monthly", "lease_advance", "lease_buyout"):
        op.add_column("contracts", sa.Column(field, sa.Numeric(18, 2)))
    for field in ("lease_first_on", "lease_advance_on", "lease_buyout_on"):
        op.add_column("contracts", sa.Column(field, sa.Date()))
    op.add_column("contracts", sa.Column("lease_months", sa.SmallInteger()))
    op.add_column("asset_requests", sa.Column("lease_total_share", sa.Numeric(18, 2)))
    op.add_column("asset_requests", sa.Column("lease_basis_price", sa.Numeric(18, 2)))
    op.add_column("payment_requests", sa.Column("lease_part", sa.String(10)))
    op.create_unique_constraint("uq_payment_requests_contract_lease_part", "payment_requests",
                                ["contract_id", "lease_part"])
    op.create_check_constraint("lease_part", "payment_requests",
                               "lease_part IS NULL OR (lease_part IN ('advance','buyout') AND contract_id IS NOT NULL)")


def downgrade():
    op.drop_constraint(op.f("ck_payment_requests_lease_part"), "payment_requests", type_="check")
    op.drop_constraint("uq_payment_requests_contract_lease_part", "payment_requests", type_="unique")
    op.drop_column("payment_requests", "lease_part")
    op.drop_column("asset_requests", "lease_total_share")
    op.drop_column("asset_requests", "lease_basis_price")
    for field in ("lease_monthly", "lease_months", "lease_first_on", "lease_advance",
                  "lease_advance_on", "lease_buyout", "lease_buyout_on"):
        op.drop_column("contracts", field)
