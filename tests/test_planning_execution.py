"""Multi-process recovery exercises only the private SQLite fixture and synthetic roads."""
import json
import multiprocessing as mp
import os
import time

import pytest
from sqlalchemy import func, select

from app import plan_service
from app.database import make_engine, session_factory, start_write
from app.models import Account, AuditEvent, PlanningJob, PlanningExecution, PlanVersion, now
from app.plan_service import PlanningRunner
from app.planning_budget import RoundAllocator
from test_plan_api import frozen, new_job, waited
from test_planning_queue_deadline import common_result
from test_planning_worker_lifecycle import runner
from test_stage4 import basis


def _crash_after_checkpoint(settings):
    engine = make_engine(settings)
    worker = PlanningRunner(engine, session_factory(engine), settings)

    def crash(body, road, *args, **kwargs):
        road.save_incumbent(common_result(body))
        os._exit(17)

    plan_service.optimize_deep = crash
    worker.run(worker.claim())


def _competing_claim(settings, out):
    engine = make_engine(settings)
    claim = PlanningRunner(engine, session_factory(engine), settings).claim()
    out.put((str(claim), claim.generation) if claim else None)
    engine.dispose()


def _expire(runner, job_id):
    with runner.sessions() as db:
        start_write(db, runner.engine)
        db.get(PlanningJob, job_id).lease_until = now() - 1
        db.commit()


@pytest.mark.parametrize('explicit', [2.5, 9000.5])
def test_frozen_wall_contract(basis, runner, explicit):
    job_id = new_job(basis[0], frozen(basis), seed=12345, wall_budget_seconds=explicit)['id']
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        assert state.deadline == db.get(PlanningJob, job_id).created_at + explicit
        assert state.wall_seconds == explicit and state.used_seconds == 0
        assert json.loads(state.identity_json)['seed'] == 12345


def test_two_processes_claim_once(basis, runner):
    job_id = new_job(basis[0], frozen(basis))['id']
    ctx = mp.get_context('spawn')
    out = ctx.Queue()
    children = [ctx.Process(target=_competing_claim, args=(runner.settings, out)) for _ in range(2)]
    for child in children:
        child.start()
    for child in children:
        child.join(timeout=15)
        assert child.exitcode == 0
    answers = [out.get(timeout=2) for _ in children]
    assert answers.count(None) == 1 and (job_id, 1) in answers
    out.close()


def test_crash_recovers_routes_and_balance_once(basis, runner, monkeypatch):
    job_id = new_job(basis[0], frozen(basis), budget_seconds=100)['id']
    ctx = mp.get_context('spawn')
    child = ctx.Process(target=_crash_after_checkpoint, args=(runner.settings,))
    child.start()
    child.join(timeout=15)
    assert child.exitcode == 17
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        assert state.used_seconds > 0 and state.generation == 1
        assert 'total_fee' not in state.checkpoint and 'allocation' in state.checkpoint
        state.used_seconds = 22.5
        original_deadline = state.deadline
        db.commit()
    _expire(runner, job_id)
    lease = runner.claim()
    assert lease.generation == 2
    observed = []

    def solve(body, road, seconds, *args, **kwargs):
        observed.append((seconds, road.resume_result['total_fee']))
        return common_result(body)

    monkeypatch.setattr(plan_service, 'optimize_deep', solve)
    runner.run(lease)
    runner.run(lease)
    assert 0 < observed[0][0] <= 77.5 and observed[0][1] == '15.75' and len(observed) == 1
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        assert state.deadline == original_deadline and state.used_seconds >= 22.5
        assert state.recovery == 'REPRICED_WITH_NEW_ROADS'
        assert db.scalar(select(func.count()).select_from(PlanVersion)) == 1
        assert db.scalar(select(func.count()).select_from(AuditEvent).where(AuditEvent.action == 'PLAN_DRAFT')) == 1


@pytest.mark.parametrize('raises', [False, True])
def test_late_result_or_error_cannot_finish_new_owner(basis, runner, monkeypatch, raises):
    job_id = new_job(basis[0], frozen(basis))['id']
    old = runner.claim()
    other = PlanningRunner(runner.engine, runner.sessions, runner.settings)
    claims = []

    def stale(body, *args, **kwargs):
        _expire(runner, job_id)
        claims.append(other.claim())
        if raises:
            raise RuntimeError()
        return common_result(body)

    monkeypatch.setattr(plan_service, 'optimize_deep', stale)
    runner.run(old)
    assert claims[0].generation == old.generation + 1
    assert not runner.renew_lease(old)
    assert not runner._update_running(old, progress='{}', checkpoint='stale')
    with runner.sessions() as db:
        row = db.get(PlanningJob, job_id)
        assert row.status == 'RUNNING' and row.error_code is None
        assert db.get(PlanningExecution, job_id).checkpoint is None
        assert db.scalar(select(PlanVersion.id)) is None


@pytest.mark.parametrize('change,expected', [('disabled', 'ACCOUNT_DISABLED'), ('input', 'INPUT_CHANGED'),
                                              ('expired', 'WALL_BUDGET'), ('empty', 'TIME_BUDGET')])
def test_recovery_rejects_before_adapter(basis, runner, monkeypatch, change, expected):
    job_id = new_job(basis[0], frozen(basis))['id']
    runner.claim()
    _expire(runner, job_id)
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        job = db.get(PlanningJob, job_id)
        if change == 'disabled':
            db.get(Account, job.created_by).active = False
        elif change == 'input':
            job.request = json.dumps({**json.loads(job.request), 'seed': 721})
        elif change == 'expired':
            state.deadline = time.time() - 1
        else:
            state.used_seconds = state.compute_seconds
        db.commit()
    monkeypatch.setattr(plan_service, 'SyntheticRoad', lambda *a: pytest.fail('unexpected road startup'))
    runner.run(runner.claim())
    with runner.sessions() as db:
        assert db.get(PlanningJob, job_id).error_code == expected


def test_asgi_process_supervisor_runs_private_job(basis, runner):
    runner.settings.planning_worker_process = True
    runner.start()
    try:
        job = new_job(basis[0], frozen(basis), budget_seconds=3)
        done = waited(basis[0], job)
        assert done['status'] == 'COMPLETED'
        assert runner.process.pid != os.getpid() and runner.process.is_alive()
    finally:
        runner.close()
    assert not runner.thread.is_alive()


def test_round_allocator_explores_measures_then_yields_to_selection():
    profiles = [('slow', 1), ('useful', 1)]
    policy = RoundAllocator(profiles)
    assert policy.choose(100, 3, False)[2]['reason'] == 'FIRST_COMPLETE'
    for index, key in enumerate(profiles):
        action, duration, reason = policy.choose(100, 3, True)
        assert action == key and duration <= 20 and reason['reason'] == 'EXPLORE'
        policy.observe(key, 10, index, 4 * index, 4, 8 if not index else 0)
    chosen, duration, decision = policy.choose(50, 3, True)
    assert chosen == profiles[1] and decision['reason'] == 'MARGINAL_GAIN'
    assert 0 < duration <= 50
    for _ in range(4):
        policy.observe(chosen, 1, 0, 0, 0, 0)
    assert policy.choose(40, 3, True)[1] == 0


def test_supervisor_releases_only_the_dead_child(basis, runner):
    from app.planning_process import release_joined_child
    job_id = new_job(basis[0], frozen(basis), budget_seconds=3)['id']
    old = runner.claim()
    release_joined_child(runner, (job_id, old.generation), time.time())
    new = runner.claim()
    assert new.generation == old.generation + 1
    release_joined_child(runner, (job_id, old.generation), time.time())
    assert runner.renew_lease(new) and not runner.renew_lease(old)
    with runner.sessions() as db:
        assert db.get(PlanningExecution, job_id).used_seconds < 3


@pytest.mark.parametrize('broken,expected', [(True, 'DISCARDED_CORRUPT_CHECKPOINT'),
                                             (False, 'DISCARDED_CHANGED_RULES')])
def test_unusable_checkpoint_reverts_to_cold_search(basis, runner, monkeypatch, broken, expected):
    job_id = new_job(basis[0], frozen(basis))['id']
    runner.claim()
    _expire(runner, job_id)
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        state.checkpoint = 'invalid'
        if not broken:
            state.identity_json = json.dumps({**json.loads(state.identity_json), 'rules': 'old'})
        db.commit()

    def solve(body, road, *args, **kwargs):
        assert road.resume_result is None
        return common_result(body)

    monkeypatch.setattr(plan_service, 'optimize_deep', solve)
    runner.run(runner.claim())
    with runner.sessions() as db:
        assert db.get(PlanningExecution, job_id).recovery == expected
        assert db.get(PlanningJob, job_id).status == 'COMPLETED'


def test_commit_delay_rolls_back_version_summary_and_audit(basis, runner, monkeypatch):
    from sqlalchemy.orm import Session
    from app.models import PlanSummary
    job_id = new_job(basis[0], frozen(basis), wall_budget_seconds=90)['id']
    lease = runner.claim()
    commit = Session.commit
    with runner.sessions() as db:
        deadline = db.get(PlanningExecution, job_id).deadline

    def cross_deadline(db):
        if db.scalar(select(PlanVersion.id).where(PlanVersion.job_id == job_id)):
            monkeypatch.setattr(plan_service, 'epoch_now', lambda: deadline + 1)
        return commit(db)

    monkeypatch.setattr(Session, 'commit', cross_deadline)
    monkeypatch.setattr(plan_service, 'optimize_deep', lambda body, *a, **kw: common_result(body))
    runner.run(lease)
    with runner.sessions() as db:
        assert db.get(PlanningJob, job_id).error_code == 'WALL_BUDGET'
        assert db.scalar(select(PlanVersion.id)) is None
        assert db.scalar(select(PlanSummary.plan_id)) is None
        assert db.scalar(select(AuditEvent.id).where(AuditEvent.action == 'PLAN_DRAFT')) is None


def test_display_and_execution_deadline_stay_frozen_if_defaults_change(basis, runner, monkeypatch):
    from app import planning_budget
    client = basis[0]
    job = new_job(client, frozen(basis), budget_seconds=300)
    monkeypatch.setattr(planning_budget, 'EXTRA_MULTIPLIER', 3)
    assert client.get('/api/planning/jobs/' + job['id']).json()['wall_budget_seconds'] == 900
    with runner.sessions() as db:
        assert db.get(PlanningExecution, job['id']).wall_seconds == 900
