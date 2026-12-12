"""Disposable read models. Keep every original version and job unchanged."""
from alembic import op
import sqlalchemy as sa

revision = "0009_plan_summaries"
down_revision = "0008_planning_execution"
branch_labels = depends_on = None


def upgrade():
    op.create_table('plan_summaries',
        sa.Column('plan_id', sa.String(36), sa.ForeignKey('plan_versions.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('delivery_date', sa.String(10), nullable=False),
        sa.Column('group_id', sa.String(36)),
        sa.Column('snapshot_id', sa.String(36), nullable=False),
        sa.Column('version', sa.Integer, nullable=False),
        sa.Column('input_fingerprint', sa.String(64), nullable=False),
        sa.Column('job_status', sa.String(20)),
        sa.Column('road_status', sa.String(64), nullable=False),
        sa.Column('verified_min_cents', sa.BigInteger),
        sa.Column('verified_min_version', sa.Integer),
        *(sa.Column(k, sa.BigInteger, nullable=False) for k in ('total_cents', 'dedicated_cents', 'common_cents')),
        *(sa.Column(k, sa.Integer, nullable=False) for k in ('covered_count', 'vehicle_count', 'unassigned_count',
                                                             'blocking_issue_count', 'reference_notice_count', 'schema_version')),
        sa.Column('valid', sa.Boolean, nullable=False),
        sa.Column('confirmable', sa.Boolean, nullable=False),
        *(sa.Column(k, sa.String(64), nullable=False) for k in ('road_source', 'content_hash', 'checksum')))
    op.create_index('ix_summary_price', 'plan_summaries',
                    ['delivery_date', 'group_id', 'snapshot_id', 'blocking_issue_count', 'total_cents'])
    op.create_index('ix_plan_scope_version', 'plan_versions', ['delivery_date', 'group_id', 'version'])
    op.create_table('planning_job_summaries',
        sa.Column('job_id', sa.String(36), sa.ForeignKey('planning_jobs.id', ondelete='CASCADE'), primary_key=True),
        sa.Column('budget', sa.Text, nullable=False),
        sa.Column('summary', sa.Text))
    op.create_table('planning_progress',
        sa.Column('id', sa.Integer, primary_key=True),
        sa.Column('job_id', sa.String(36), sa.ForeignKey('planning_jobs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('payload', sa.Text, nullable=False))
    op.create_index('ix_progress_cursor', 'planning_progress', ['job_id', 'id'])
    # Invalidate even on raw SQL writes from an older worker or a recovery tool.
    for source, fields, dest, key in (
        ('plan_versions', 'content, content_hash', 'plan_summaries', 'plan_id'),
        ('planning_jobs', 'request', 'planning_job_summaries', 'job_id'),
    ):
        trigger = f'invalidate_{dest}'
        sql = f'DELETE FROM {dest} WHERE {key}=OLD.id;'
        if op.get_bind().dialect.name == 'sqlite':
            op.execute(f'CREATE TRIGGER {trigger} AFTER UPDATE OF {fields} ON {source} BEGIN {sql} END')
        else:
            op.execute(f'CREATE FUNCTION {trigger}() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {sql} RETURN NEW; END $$')
            op.execute(f'CREATE TRIGGER {trigger} AFTER UPDATE OF {fields} ON {source} FOR EACH ROW EXECUTE FUNCTION {trigger}()')


    sql = 'UPDATE planning_job_summaries SET summary=NULL WHERE job_id=OLD.id;'
    if op.get_bind().dialect.name == 'sqlite':
        op.execute(f'CREATE TRIGGER clear_result AFTER UPDATE OF result ON planning_jobs BEGIN {sql} END')
    else:
        op.execute(f'CREATE FUNCTION clear_result() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN {sql} RETURN NEW; END $$')
        op.execute('CREATE TRIGGER clear_result AFTER UPDATE OF result ON planning_jobs FOR EACH ROW EXECUTE FUNCTION clear_result()')


def downgrade():
    # sqlite3 legacy mode does not BEGIN on DDL. Roll back derived tables too
    # if an older migration later rejects this downgrade.
    bind = op.get_bind()
    if bind.dialect.name == 'sqlite' and not bind.connection.driver_connection.in_transaction:
        bind.exec_driver_sql("BEGIN")
    if bind.dialect.name == 'sqlite':
        op.execute('DROP TRIGGER IF EXISTS clear_result')
    else:
        op.execute('DROP TRIGGER IF EXISTS clear_result ON planning_jobs')
        op.execute('DROP FUNCTION IF EXISTS clear_result()')
    for source, dest in [('plan_versions', 'plan_summaries'), ('planning_jobs', 'planning_job_summaries')]:
        trigger = f'invalidate_{dest}'
        if op.get_bind().dialect.name == 'sqlite':
            op.execute(f'DROP TRIGGER IF EXISTS {trigger}')
        else:
            op.execute(f'DROP TRIGGER IF EXISTS {trigger} ON {source}')
            op.execute(f'DROP FUNCTION IF EXISTS {trigger}()')
    op.drop_index('ix_plan_scope_version', table_name='plan_versions')
    for table in ('planning_progress', 'planning_job_summaries', 'plan_summaries'):
        op.drop_table(table)
