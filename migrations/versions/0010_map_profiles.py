"""Separate saved map credentials from the current workspace selection."""
from alembic import op
import sqlalchemy as sa

revision = '0010_map_profiles'
down_revision = '0009_plan_summaries'
branch_labels = depends_on = None


def upgrade():
    op.create_table('map_profiles',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('revision', sa.Integer, nullable=False),
        sa.Column('profiles', sa.JSON, nullable=False),
        sa.Column('active', sa.JSON(none_as_null=True), nullable=True),
        sa.CheckConstraint('id = 1', name='ck_map_profiles_singleton'))


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite' and not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN")
    if bind.scalar(sa.text('SELECT count(*) FROM map_profiles')):
        raise RuntimeError('存在地图配置记录，不能无损降级，请恢复升级前的备份。')
    op.drop_table('map_profiles')
