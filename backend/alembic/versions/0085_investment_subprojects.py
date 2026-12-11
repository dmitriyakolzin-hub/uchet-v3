"""Подпроекты и инвестпроект в оплатах.

Revision ID: 0085
Revises: 0084
"""

import sqlalchemy as sa
from alembic import op

revision = "0085"
down_revision = "0084"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("investment_projects", sa.Column("funding_source", sa.String(255), nullable=False, server_default=""))
    op.add_column("investment_projects", sa.Column("funding_party", sa.String(255), nullable=False, server_default=""))
    for table, column in (
        ("investment_projects", "parent_id"),
        ("payment_requests", "project_id"),
        ("operations", "project_id"),
    ):
        op.add_column(table, sa.Column(column, sa.BigInteger(), nullable=True))
        op.create_foreign_key(
            op.f(f"fk_{table}_{column}_investment_projects"), table,
            "investment_projects", [column], ["id"], ondelete="RESTRICT",
        )
        op.create_index(op.f(f"ix_{table}_{column}"), table, [column])
    op.create_check_constraint(
        op.f("ck_investment_projects_not_self_parent"),
        "investment_projects", "parent_id IS NULL OR parent_id <> id",
    )
    op.execute("""
        UPDATE payment_requests p SET project_id = r.project_id
        FROM asset_requests r
        WHERE p.asset_request_id = r.id AND r.cost_kind = 'invest'
    """)
    op.execute("""
        UPDATE operations o SET project_id = p.project_id
        FROM (
            SELECT operation_id, min(project_id) AS project_id
            FROM payment_requests
            WHERE operation_id IS NOT NULL
            GROUP BY operation_id
            HAVING count(*) = count(project_id) AND count(DISTINCT project_id) = 1
        ) p
        WHERE o.id = p.operation_id AND o.project_id IS NULL
    """)


def downgrade():
    op.drop_constraint(op.f("ck_investment_projects_not_self_parent"), "investment_projects", type_="check")
    for table, column in (
        ("operations", "project_id"), ("payment_requests", "project_id"), ("investment_projects", "parent_id"),
    ):
        op.drop_index(op.f(f"ix_{table}_{column}"), table_name=table)
        op.drop_constraint(op.f(f"fk_{table}_{column}_investment_projects"), table, type_="foreignkey")
        op.drop_column(table, column)
    op.drop_column("investment_projects", "funding_source")
    op.drop_column("investment_projects", "funding_party")
