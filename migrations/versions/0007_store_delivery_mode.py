"""Restrict the delivery methods available to each store."""
from alembic import op
import sqlalchemy as sa

revision = "0007_store_delivery_mode"
down_revision = "0006_group_workflows"
branch_labels = depends_on = None


def upgrade():
    # A column-level CHECK avoids rebuilding stores with inbound SQLite FKs.
    op.add_column("stores", sa.Column(
        "delivery_mode", sa.String(16),
        sa.CheckConstraint("delivery_mode IN ('AUTO', 'DEDICATED_ONLY', 'COMMON_ONLY')",
                           name="ck_stores_delivery_mode"),
        nullable=False, server_default="AUTO",
    ))


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM stores WHERE delivery_mode <> 'AUTO'")):
        raise RuntimeError("门店已设置配送方式限制，不能无损降级。请使用升级前数据库备份恢复。")
    op.drop_column("stores", "delivery_mode")
