"""Реквизиты и файл документа поставщика при приёмке имущества."""
import sqlalchemy as sa
from alembic import op

revision = "0088"
down_revision = "0087"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("asset_receipts", sa.Column("document_number", sa.String(100), nullable=False, server_default=""))
    op.add_column("asset_receipts", sa.Column("document_date", sa.Date()))
    op.add_column("asset_receipts", sa.Column("supplier_document_id", sa.BigInteger(),
        sa.ForeignKey("asset_request_documents.id", name=op.f("fk_asset_receipts_supplier_document_id_asset_request_documents"), ondelete="RESTRICT")))


def downgrade():
    op.drop_column("asset_receipts", "supplier_document_id")
    op.drop_column("asset_receipts", "document_date")
    op.drop_column("asset_receipts", "document_number")
