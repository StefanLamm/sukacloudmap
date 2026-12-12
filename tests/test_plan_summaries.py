"""All rows belong to the private per-test DB created by conftest."""
import json

from alembic import command
from sqlalchemy import delete, select, text, update

from app.database import migrate, migrations_config
from app.models import PlanningProgress, PlanSummary, PlanVersion
from app.plan_queries import history_candidates, version_page
from app.plan_summaries import backfill_batch
from test_group_read_queries import statements
from test_plan_api import frozen
from test_plan_queries import seed_versions
from test_stage4 import DAY, basis


def test_mixed_pages_and_interrupted_backfill_preserve_cost_coverage_and_rank(basis, app):
    snapshot = frozen(basis)
    ids = seed_versions(app, snapshot, 5)
    with app.state.sessions() as db:
        db.execute(delete(PlanSummary).where(PlanSummary.plan_id.in_(ids[::2])))
        db.execute(update(PlanSummary).where(PlanSummary.plan_id == ids[1]).values(total_cents=0))
        db.commit()
    with app.state.sessions() as db:
        expected = history_candidates(db, DAY, None, snapshot)
        assert [i['id'] for i in expected] == ids[::-1]
        assert all(i['total_cents'] == 1575 and i['covered_count'] == 2 for i in expected)
        first = version_page(db, DAY, None, 0, 2)
        cursor = first['next_before_version']
        found = [i['id'] for i in first['items']]
        while cursor:
            page = version_page(db, DAY, None, 0, 2, before_version=cursor)
            cursor = page['next_before_version']
            found.extend(i['id'] for i in page['items'])
        assert found == ids[::-1]
    cursor = ''
    total = 0
    while cursor is not None:
        with app.state.sessions() as db:
            result = backfill_batch(db, cursor, 2)
            db.commit()
            assert not result['damaged']
            cursor = result['next_cursor']
            total += result['repaired']
    assert total == 4
    with app.state.sessions() as db:
        assert backfill_batch(db)['repaired'] == 0
    with app.state.sessions() as db, statements(db) as queries:
        assert history_candidates(db, DAY, None, snapshot) == expected
        assert len(queries) == 1 and 'plan_versions.content as' not in queries[0]


def test_sql_tamper_invalidates_and_blocks_every_reader(basis, app):
    client = basis[0]
    snapshot = frozen(basis)
    first, last = seed_versions(app, snapshot, 2)
    with app.state.engine.begin() as conn:
        conn.execute(text("UPDATE plan_versions SET content = '{}' WHERE id = :id"), dict(id=last))
    with app.state.sessions() as db:
        assert db.get(PlanSummary, last) is None
        valid, damaged = history_candidates(db, DAY, None, snapshot)
        assert valid['id'] == first and damaged['integrity_error']
        assert backfill_batch(db)['damaged'] == [last]
    url = '/api/planning/plans/' + last
    for suffix in ('', '/export.xlsx', '/export.json'):
        assert client.get(url + suffix).json()['code'] == 'PLAN_INTEGRITY'
    for suffix in ('/confirm', '/restore'):
        assert client.post(url + suffix, json={'expected_head': 2}).json()['code'] == 'PLAN_INTEGRITY'
    assert client.get(f'/api/planning/days/{DAY}/plans').json()['code'] == 'PLAN_INTEGRITY'


def test_resume_progress_filters_job_and_avoids_bodies(basis, app):
    client = basis[0]
    seed_versions(app, frozen(basis), 2)
    with app.state.sessions() as db:
        for n in range(6):
            db.add(PlanningProgress(job_id=f'job-0{n % 2}', payload=json.dumps({'_progress': {'round_index': n}})))
        db.commit()
    url = '/api/planning/jobs/job-00/progress'
    first = client.get(url + '?limit=2').json()
    assert first['has_more']
    assert [i['progress']['round_index'] for i in first['items']] == [0, 2]
    second = client.get(url, params={'after': first['cursor']}).json()
    assert not second['has_more'] and second['items'][0]['progress']['round_index'] == 4
    assert client.get(url, params={'after': second['cursor']}).json()['items'] == []
    assert client.get('/api/planning/jobs/missing/progress').status_code == 404


def test_rollback_preserves_saved_content_export_and_components(basis, app):
    app.state.planning_runner.close()
    client = basis[0]
    plan_id, = seed_versions(app, frozen(basis), 1)
    path = '/api/planning/plans/' + plan_id + '/export.json'
    before = client.get(path).json()
    with app.state.engine.begin() as conn:
        cfg = migrations_config()
        cfg.attributes['connection'] = conn
        command.downgrade(cfg, '0007_store_delivery_mode')
        assert conn.scalar(text('SELECT count(*) FROM plan_versions')) == 1
        assert conn.scalar(text('SELECT content_hash FROM plan_versions')) == before['content_hash']
        assert not conn.execute(text('PRAGMA foreign_key_check')).all()
    migrate(app.state.engine)
    assert client.get(path).json() == before
    with app.state.sessions() as db:
        assert backfill_batch(db)['repaired'] == 1
        db.commit()
        summary = db.scalar(select(PlanSummary))
        assert summary.dedicated_cents == 0 and summary.common_cents == summary.total_cents == 1575


def test_recorded_minimum_is_not_cheapest_stored_price_and_job_backfill_is_bounded(basis, app):
    from app.models import InputSnapshot, PlanningJob, PlanningJobSummary
    from app.plan_queries import job_detail, reviewed_minimum
    from app.plan_service import append_version
    from app.plan_summaries import backfill_jobs_batch
    from app.planning_content import encode
    from test_planning_queue_deadline import common_result

    snapshot = frozen(basis)
    seed_versions(app, snapshot, 2)
    with app.state.sessions() as db:
        snap = db.get(InputSnapshot, snapshot)
        result = common_result(json.loads(snap.content))
        result['algorithm'].update(history={'verified_min_fee': '18.50', 'verified_min_version': 1},
                                   diagnostics=['large'] * 800)
        append_version(db, snap, result, snap.created_by, snap.created_by_name)
        job = db.get(PlanningJob, 'job-00')
        job.result = encode(result)
        db.flush()
        db.execute(delete(PlanningJobSummary))
        db.commit()
    with app.state.sessions() as db:
        assert reviewed_minimum(db, DAY, None, 1) is None
        assert reviewed_minimum(db, DAY, None, 3) == {'version': 1, 'fee': '18.50'}
        expected = job_detail(db, 'job-00')['summary']
        assert 'diagnostics' not in expected['algorithm']
        first = backfill_jobs_batch(db, limit=1)
        db.commit()
    with app.state.sessions() as db:
        assert backfill_jobs_batch(db, first['next_cursor'])['repaired'] == 1
        db.commit()
        assert backfill_jobs_batch(db)['repaired'] == 0
        assert job_detail(db, 'job-00')['summary'] == expected
        assert len(db.get(PlanningJobSummary, 'job-00').summary) < 500
