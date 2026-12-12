"""Read budgets and response compatibility for real, isolated planning rows."""
import json

import pytest

from app import plan_queries
from app.models import InputSnapshot, PlanningJob, PlanVersion
from app.plan_service import append_version
from app.planning_inputs import encode
from test_demand_groups import create_group, manual
from test_group_read_queries import statements
from test_plan_api import frozen
from test_planning_queue_deadline import common_result
from test_stage4 import DAY, basis


def seed_versions(app, snapshot_id, count):
    with app.state.sessions() as db:
        snap = db.get(InputSnapshot, snapshot_id)
        result = common_result(json.loads(snap.content))
        plan_ids = []
        for n in range(count):
            job = PlanningJob(id=f'job-{n:02}', created_at=1000, group_id=snap.group_id,
                              delivery_date=DAY, created_by=snap.created_by, created_by_name=snap.created_by_name,
                              snapshot_id=snapshot_id, kind='OPTIMIZE', status='COMPLETED',
                              request=encode({'budget_seconds': 1000}), result=encode(result))
            db.add(job)
            db.flush()
            plan = append_version(db, snap, result, snap.created_by, snap.created_by_name, job_id=job.id)
            plan_ids.append(plan.id)
        db.commit()
        return plan_ids


def test_job_history_joins_only_plan_id_and_filters_active_before_limit(basis, app):
    client, _, _, store, *_ = basis
    app.state.planning_runner.close()
    group = create_group(client)
    snapshot = manual(client, group, [{'store_id': store['id'], 'pieces': 2}])['snapshot_id']
    plans = seed_versions(app, snapshot, 20)
    with app.state.sessions() as db:
        snap = db.get(InputSnapshot, snapshot)
        db.add(PlanningJob(id='earliest', created_at=1000, group_id=snap.group_id,
                           delivery_date=DAY, created_by=snap.created_by, created_by_name=snap.created_by_name,
                           snapshot_id=snapshot, kind='MANUAL', status='RUNNING',
                           request=encode({'budget_seconds': 300}), result=encode({'_progress': {'stage': 'SAVING'}})))
        db.commit()
    with app.state.sessions() as db, statements(db) as queries:
        rows = plan_queries.recent_jobs(db, DAY, group['id'])['items']
    assert len(queries) == 1 and 'plan_versions.content' not in queries[0]
    assert [row['plan_id'] for row in rows] == plans[::-1]
    assert all(row['progress']['stage'] == 'COMPLETE' and row['wall_budget_seconds'] == 2800 for row in rows)
    with app.state.sessions() as db, statements(db) as queries:
        detail = plan_queries.job_detail(db, 'job-19')
    assert detail['plan_id'] == plans[-1] and detail['summary'] == rows[0]['summary']
    assert len(queries) == 1 and 'plan_versions.content' not in queries[0]
    url = f'/api/planning/days/{DAY}/jobs'
    assert client.get(url, params={'active_only': True}).json()['items'] == []
    active = client.get(url, params={'group_id': group['id'], 'active_only': True}).json()['items']
    assert [row['id'] for row in active] == ['earliest']
    assert active[0]['progress']['stage'] == 'SAVING' and active[0]['plan_id'] is None
    assert len(client.get(url, params={'group_id': group['id']}).json()['items']) == 20


def test_version_page_reuses_snapshot_checks_and_preserves_total_head_and_offset(basis, app, monkeypatch):
    client, _, _, store, *_ = basis
    snapshot = frozen(basis)
    ids = seed_versions(app, snapshot, 20)
    with app.state.sessions() as db:
        frozen_at = plan_queries.stamp(db.get(InputSnapshot, snapshot).created_at)
    group = create_group(client)
    manual(client, group, [{'store_id': store['id'], 'pieces': 9}])
    calls = []
    original = plan_queries.snapshot_input_is_current

    def observed(db, snap, context):
        calls.append((snap.id, snap.content is None))
        return original(db, snap, context)

    monkeypatch.setattr(plan_queries, 'snapshot_input_is_current', observed)
    for offset, size in [(0, 20), (1, 1), (20, 10)]:
        with app.state.sessions() as db, statements(db) as queries:
            page = plan_queries.version_page(db, DAY, None, offset, size)
        assert page['total'] == page['head_version'] == 20
        assert all(r['snapshot_created_at'] == frozen_at for r in page['items'])
        assert [r['id'] for r in page['items']] == ids[::-1][offset:offset + size]
        assert all(not r['input_changed'] and r['total_fee'] == '15.75' for r in page['items'])
        assert sum('from input_snapshots' in q for q in queries) == int(offset < 20)
    assert calls == [(snapshot, True)] * 2
    assert client.patch('/api/stores/' + store['id'], json={
        'expected_revision': store['revision'], 'delivery_mode': 'DEDICATED_ONLY'}).status_code == 200
    page = client.get(f'/api/planning/days/{DAY}/plans').json()
    assert len(page['items']) == 10 and all(r['input_changed'] for r in page['items'])
    assert calls[-1] == (snapshot, False)


def test_version_detail_verifies_once_and_list_and_detail_reject_corruption(basis, app, monkeypatch):
    client = basis[0]
    plan_id, = seed_versions(app, frozen(basis), 1)
    url = '/api/planning/plans/' + plan_id
    verified = []
    original = plan_queries.verified_body

    def check(row):
        verified.append(row.id)
        return original(row)

    monkeypatch.setattr(plan_queries, 'verified_body', check)
    assert client.get(url).json()['result']['total_fee'] == '15.75'
    assert verified == [plan_id]
    for bad in ('{}', '{'):
        with app.state.sessions() as db:
            db.get(PlanVersion, plan_id).content = bad
            db.commit()
        for endpoint in (url, f'/api/planning/days/{DAY}/plans'):
            response = client.get(endpoint)
            assert response.status_code == 500 and response.json()['code'] == 'PLAN_INTEGRITY'


@pytest.mark.parametrize('bad', ['{', '[]', '{"budget_seconds":"bad","wall_budget_seconds":false}'])
def test_rejected_request_does_not_hide_other_job_history(basis, app, bad):
    client = basis[0]
    seed_versions(app, frozen(basis), 2)
    with app.state.sessions() as db:
        row = db.get(PlanningJob, 'job-00')
        row.status, row.request, row.result, row.error_code = 'FAILED', bad, None, 'PLANNING_FAILED'
        db.commit()
    history = client.get(f'/api/planning/days/{DAY}/jobs').json()['items']
    assert [r['status'] for r in history] == ['COMPLETED', 'FAILED']
    assert client.get('/api/planning/jobs/job-00').json()['error_code'] == 'PLANNING_FAILED'
