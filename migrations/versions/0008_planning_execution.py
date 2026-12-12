"""Keep durable execution state separate from historical jobs and plan bodies."""
from alembic import op
import sqlalchemy as sa

revision = '0008_planning_execution'
down_revision = '0007_store_delivery_mode'
branch_labels = depends_on = None


def upgrade():
    op.create_table(
        'planning_executions',
        sa.Column('job_id', sa.String(36), sa.ForeignKey('planning_jobs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('generation', sa.Integer, nullable=False),
        sa.Column('deadline', sa.Double, nullable=False),
        sa.Column('wall_seconds', sa.Double, nullable=False),
        sa.Column('compute_seconds', sa.Double, nullable=False),
        sa.Column('used_seconds', sa.Double, nullable=False),
        sa.Column('metered_at', sa.Double),
        sa.Column('identity_json', sa.Text, nullable=False),
        sa.Column('checkpoint', sa.Text),
        sa.Column('recovery', sa.String(80)),
    )


def downgrade():
    if op.get_bind().scalar(sa.text(
        "SELECT count(*) FROM planning_executions e JOIN planning_jobs j ON j.id=e.job_id "
        "WHERE j.status IN ('QUEUED','RUNNING')"
    )):
        raise RuntimeError('仍有待执行或运行中的规划任务，请先停止受理并等待任务结束。')
    op.drop_table('planning_executions')
