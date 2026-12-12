"""Exercise the actual worker against a private database without timing races."""
from contextlib import contextmanager
import json
import re

import pytest
from sqlalchemy import event, select

from app import plan_service as service
from app.database import start_write
from app.models import Account, AuditEvent, PlanningJob, PlanVersion
from test_daily_deep_jobs import install_workflow
from test_plan_api import frozen, new_job
from test_stage4 import basis


@pytest.fixture
def runner(app, basis):
    worker = app.state.planning_runner
    worker.close()
    worker.stop_event.clear()
    app.state.settings.planning_road_source = 'TEST_GRID'
    return worker


@contextmanager
def selected_columns(engine):
    selects = []

    def capture(_conn, _cursor, statement, *args):
        if statement.lstrip().upper().startswith('SELECT'):
            selects.append(set(re.findall(r'\b\w+\.\w+', ' '.join(statement.lower().split()).split(' from ')[0])))

    event.listen(engine, 'before_cursor_execute', capture)
    try:
        yield selects
    finally:
        event.remove(engine, 'before_cursor_execute', capture)


def manual_job(basis, *, complete=True):
    client, _, _, first, second, _ = basis
    draft = {'routes': [], 'common_ids': [first['id']], 'unassigned_ids': []}
    draft['common_ids' if complete else 'unassigned_ids'].append(second['id'])
    return new_job(client, frozen(basis), kind='MANUAL', draft=draft)['id']


def assert_unpublished(runner, job_id, status, error):
    with runner.sessions() as db:
        row = db.get(PlanningJob, job_id)
        assert (row.status, row.error_code) == (status, error)
        assert row.finished_at is not None
        assert db.scalar(select(PlanVersion.id)) is None
        assert db.scalar(select(AuditEvent.id).where(AuditEvent.action == 'PLAN_DRAFT')) is None


@pytest.mark.parametrize('complete', [True, False])
def test_manual_cancellation_after_calculation_does_not_publish(basis, runner, monkeypatch, complete):
    client = basis[0]
    job_id = manual_job(basis, complete=complete)
    assert runner.claim() == job_id
    original = service.allocate_dedicated

    def cancel_before_publication(*args, **kwargs):
        result = original(*args, **kwargs)
        assert result['fees_complete'] is complete
        response = client.post('/api/planning/jobs/' + job_id + '/cancel')
        assert response.status_code == 200 and response.json()['cancel_requested']
        return result

    monkeypatch.setattr(service, 'allocate_dedicated', cancel_before_publication)
    runner.run(job_id)
    assert_unpublished(runner, job_id, 'CANCELLED', 'CANCELLED')
    view = client.get('/api/planning/jobs/' + job_id).json()
    assert view['plan_id'] is None and view['summary'] is None and '未保存' in view['progress']['message']


def test_disabled_creator_cannot_publish_manual_draft(basis, runner, monkeypatch):
    job_id = manual_job(basis)
    assert runner.claim() == job_id
    original = service.allocate_dedicated

    def disable_before_publication(*args, **kwargs):
        result = original(*args, **kwargs)
        with runner.sessions() as db:
            start_write(db, runner.engine)
            db.get(Account, db.get(PlanningJob, job_id).created_by).active = False
            db.commit()
        return result

    monkeypatch.setattr(service, 'allocate_dedicated', disable_before_publication)
    runner.run(job_id)
    assert_unpublished(runner, job_id, 'FAILED', 'ACCOUNT_DISABLED')


def test_verified_automatic_result_survives_late_cancellation(basis, runner, monkeypatch):
    client = basis[0]
    install_workflow(monkeypatch)
    job_id = new_job(client, frozen(basis))['id']
    assert runner.claim() == job_id
    original = service.verify_deep_result

    def cancel_after_verification(*args, **kwargs):
        original(*args, **kwargs)
        assert client.post('/api/planning/jobs/' + job_id + '/cancel').status_code == 200

    monkeypatch.setattr(service, 'verify_deep_result', cancel_after_verification)
    runner.run(job_id)
    view = client.get('/api/planning/jobs/' + job_id).json()
    assert view['status'] == 'CANCELLED' and view['plan_id']
    assert view['summary']['valid'] and '已保留' in view['progress']['message']


def test_expiry_after_version_flush_rolls_back_draft_and_audit(basis, runner, monkeypatch):
    job_id = manual_job(basis)
    assert runner.claim() == job_id
    original = service.append_version
    with runner.sessions() as db:
        expiry = db.get(PlanningJob, job_id).lease_until

    def expire_during_append(*args, **kwargs):
        result = original(*args, **kwargs)
        monkeypatch.setattr(service, 'now', lambda: expiry + 1)
        return result

    monkeypatch.setattr(service, 'append_version', expire_during_append)
    runner.run(job_id)
    assert_unpublished(runner, job_id, 'FAILED', 'WORKER_INTERRUPTED')


def test_damaged_payload_does_not_block_following_claims(basis, runner):
    job_id = manual_job(basis)
    with runner.sessions() as db:
        item = db.get(PlanningJob, job_id)
        snapshot_id = item.snapshot_id
        item.request = 'not json'
        db.commit()
    assert runner.claim() == job_id
    runner.run(job_id)
    assert_unpublished(runner, job_id, 'FAILED', 'PLANNING_FAILED')
    following = new_job(basis[0], snapshot_id)
    assert runner.claim() == following['id']


@pytest.mark.parametrize('missing', [True, False])
def test_lease_heartbeat_and_progress_do_not_load_payload_or_revive_stale_worker(
        basis, runner, monkeypatch, missing):
    job_id = manual_job(basis)
    monkeypatch.setattr(service, 'now', lambda: 100)
    with selected_columns(runner.engine) as selects:
        assert runner.claim() == job_id
        monkeypatch.setattr(service, 'now', lambda: 160)
        assert runner.renew_lease(job_id)
        assert runner._update_running(job_id, progress='{"_progress":{"stage":"RUNNING"}}')
    assert selects and all('planning_jobs.request' not in sql and 'planning_jobs.result' not in sql for sql in selects)
    with runner.sessions() as db:
        row = db.get(PlanningJob, job_id)
        assert row.lease_until == 220
        if missing:
            row.lease_until = None
            db.commit()
    monkeypatch.setattr(service, 'now', lambda: 221)
    assert not runner.renew_lease(job_id)
    assert not runner._update_running(job_id, progress='{}')
    assert runner.claim() is None
    assert_unpublished(runner, job_id, 'FAILED', 'WORKER_INTERRUPTED')
    with runner.sessions() as db:
        assert json.loads(db.get(PlanningJob, job_id).result)['_progress']['stage'] == 'RUNNING'


def test_worker_loads_request_only_once_for_manual_recalculation(basis, runner):
    job_id = manual_job(basis)
    with selected_columns(runner.engine) as selects:
        assert runner.claim() == job_id
        runner.run(job_id)
    assert sum('planning_jobs.request' in sql for sql in selects) == 1
    assert not any('planning_jobs.result' in sql or 'plan_versions.content' in sql for sql in selects)
    with runner.sessions() as db:
        assert db.get(PlanningJob, job_id).status == 'COMPLETED'
