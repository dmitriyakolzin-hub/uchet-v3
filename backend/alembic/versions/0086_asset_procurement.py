"""Подбор предложений, финансирование и юридическое согласование имущества."""
import sqlalchemy as sa
from alembic import op

revision = "0086"
down_revision = "0085"
branch_labels = None
depends_on = None


def upgrade():
    for column in (
        sa.Column("workflow_stage", sa.String(20)), sa.Column("resume_stage", sa.String(20)),
        sa.Column("procurement_employee_id", sa.BigInteger()),
        sa.Column("offer_approved_by", sa.BigInteger()), sa.Column("offer_approved_at", sa.DateTime(timezone=True)),
        sa.Column("funding_source", sa.String(1000), nullable=False, server_default=""),
        sa.Column("financing_by", sa.BigInteger()), sa.Column("financing_at", sa.DateTime(timezone=True)),
        sa.Column("legal_approved_by", sa.BigInteger()), sa.Column("legal_approved_at", sa.DateTime(timezone=True)),
        sa.Column("legal_comment", sa.String(2000), nullable=False, server_default=""),
        sa.Column("workflow_migrated", sa.Boolean(), nullable=False, server_default="false"),
    ):
        op.add_column("asset_requests", column)
    for column, target, deletion in (
        ("procurement_employee_id", "employees", "RESTRICT"),
        ("offer_approved_by", "users", "SET NULL"), ("financing_by", "users", "SET NULL"),
        ("legal_approved_by", "users", "SET NULL"),
    ):
        op.create_foreign_key(op.f(f"fk_asset_requests_{column}_{target}"), "asset_requests", target,
                              [column], ["id"], ondelete=deletion)
    op.create_index(op.f("ix_asset_requests_workflow_stage"), "asset_requests", ["workflow_stage"])
    op.create_table("asset_request_offers",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("request_id", sa.BigInteger(), sa.ForeignKey("asset_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("supplier_name", sa.String(255), nullable=False),
        sa.Column("counterparty_id", sa.BigInteger(), sa.ForeignKey("counterparties.id", ondelete="RESTRICT")),
        sa.Column("model_name", sa.String(255), nullable=False),
        sa.Column("unit_price", sa.Numeric(18, 2), nullable=False),
        sa.Column("payment_terms", sa.String(2000), nullable=False, server_default=""),
        sa.Column("delivery_terms", sa.String(2000), nullable=False, server_default=""),
        sa.Column("comment", sa.String(2000), nullable=False, server_default=""),
        sa.Column("rejected", sa.Boolean(), nullable=False, server_default="false"),
        sa.Column("created_by", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("unit_price > 0", name=op.f("ck_asset_request_offers_price")),
    )
    op.create_index(op.f("ix_asset_request_offers_request_id"), "asset_request_offers", ["request_id"])
    op.add_column("asset_requests", sa.Column("selected_offer_id", sa.BigInteger()))
    op.create_foreign_key(op.f("fk_asset_requests_selected_offer_id_asset_request_offers"), "asset_requests",
                          "asset_request_offers", ["selected_offer_id"], ["id"], ondelete="SET NULL")
    op.create_table("asset_request_documents",
        sa.Column("id", sa.BigInteger(), sa.Identity(), primary_key=True),
        sa.Column("request_id", sa.BigInteger(), sa.ForeignKey("asset_requests.id", ondelete="CASCADE"), nullable=False),
        sa.Column("offer_id", sa.BigInteger(), sa.ForeignKey("asset_request_offers.id", ondelete="CASCADE")),
        sa.Column("kind", sa.String(10), nullable=False), sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("content_type", sa.String(100), nullable=False), sa.Column("data", sa.LargeBinary(), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False),
        sa.Column("uploaded_by", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("uploaded_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    for column in ("request_id", "offer_id"):
        op.create_index(op.f(f"ix_asset_request_documents_{column}"), "asset_request_documents", [column])
    op.execute("""
        INSERT INTO asset_request_offers
            (request_id, supplier_name, counterparty_id, model_name, unit_price, comment, created_by)
        SELECT r.id, c.name, r.counterparty_id, coalesce(nullif(r.model_name, ''), r.name), r.price,
               'Перенесено из прежнего решения о закупке; повторное утверждение CEO не выполнялось', r.decided_by
        FROM asset_requests r JOIN counterparties c ON c.id = r.counterparty_id
        WHERE r.price > 0 AND r.status IN ('approved','ordered','shipped','delivered','received')
    """)
    op.execute("""
        UPDATE asset_requests r SET selected_offer_id = o.id
        FROM asset_request_offers o WHERE o.request_id = r.id
    """)
    op.execute("""
        UPDATE asset_requests SET workflow_stage = CASE status
          WHEN 'pending' THEN 'ceo_review' WHEN 'revision' THEN 'waiting'
          WHEN 'approved' THEN 'financing' WHEN 'cancelled' THEN 'trash' ELSE status END,
          resume_stage = CASE WHEN status = 'revision' THEN 'ceo_review' END,
          procurement_employee_id = employee_id, workflow_migrated = true
    """)
    op.execute("""
        INSERT INTO asset_request_events (request_id, action, details)
        SELECT id, 'workflow_migrated', 'Новый маршрут: CEO → подбор → CEO → CFO → юридическая служба ЦФУ 2.5. '
               || 'Достигнутый этап, документы и оплаты сохранены.' FROM asset_requests
    """)


def downgrade():
    op.execute("UPDATE asset_requests SET status = 'pending', route = '[\"fd\"]'::jsonb, step = 0 "
               "WHERE workflow_stage IN ('selection','offer_review','financing','legal_review','ceo_review')")
    op.drop_constraint(op.f("fk_asset_requests_selected_offer_id_asset_request_offers"), "asset_requests", type_="foreignkey")
    op.drop_column("asset_requests", "selected_offer_id")
    op.drop_table("asset_request_documents")
    op.drop_table("asset_request_offers")
    op.drop_index(op.f("ix_asset_requests_workflow_stage"), table_name="asset_requests")
    for column, target in (("procurement_employee_id", "employees"), ("offer_approved_by", "users"),
                            ("financing_by", "users"), ("legal_approved_by", "users")):
        op.drop_constraint(op.f(f"fk_asset_requests_{column}_{target}"), "asset_requests", type_="foreignkey")
    for column in ("workflow_stage", "resume_stage", "procurement_employee_id", "offer_approved_by", "offer_approved_at",
                   "funding_source", "financing_by", "financing_at", "legal_approved_by", "legal_approved_at",
                   "legal_comment", "workflow_migrated"):
        op.drop_column("asset_requests", column)
