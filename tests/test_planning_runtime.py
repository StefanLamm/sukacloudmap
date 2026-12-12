"""Queue, recovery, supervisor and host leases on synthetic inputs only."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import time
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import plan_service, planning_execution, planning_process, route_parallel
from app.database import make_engine, session_factory, start_write
from app.models import PlanningExecution, PlanningJob, PlanVersion
from app.plan_service import PlanningRunner
from app.road_service import TruckRoad
from test_plan_api import frozen, new_job, waited
from test_planning_queue_deadline import common_result
from test_planning_worker_lifecycle import runner
from test_stage4 import basis


def test_cancel_or_expire_releases_queue_before_worker_runs(basis, runner):
    client, snapshot = basis[0], frozen(basis)
    for _ in range(5):
        job = new_job(client, snapshot)
        cancelled = client.post(f"/api/planning/jobs/{job['id']}/cancel").json()
        assert cancelled['status'] == 'CANCELLED' and cancelled['finished_at']
        assert cancelled['started_at'] is None and cancelled['cancel_requested']
    old = new_job(client, snapshot)
    with runner.sessions() as db:
        db.get(PlanningExecution, old['id']).deadline = time.time() - 1
        db.commit()
    fresh = new_job(client, snapshot)
    assert runner.claim() == fresh['id']
    with runner.sessions() as db:
        prior = db.get(PlanningJob, old['id'])
        assert prior.status == 'FAILED' and prior.error_code == 'WALL_BUDGET'
        assert prior.started_at is None and db.get(PlanningExecution, prior.id).generation == 0


def test_cancel_vs_claim_has_one_winner(basis, runner):
    client = basis[0]
    job_id = new_job(client, frozen(basis))['id']
    barrier = Barrier(2)
    def claim():
        barrier.wait(timeout=5)
        return runner.claim()
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(claim)
        barrier.wait(timeout=5)
        response = client.post(f'/api/planning/jobs/{job_id}/cancel')
        assert response.status_code == 200
        lease = future.result(timeout=5)
    assert response.json()['status'] == ('RUNNING' if lease else 'CANCELLED')
    if lease:
        runner.run(lease)
    with runner.sessions() as db:
        assert db.get(PlanningJob, job_id).status == 'CANCELLED'
        assert db.get(PlanningExecution, job_id).generation == int(bool(lease))
        assert db.scalar(select(PlanVersion.id)) is None


def test_inflight_wait_crosses_meter_and_checkpoint_then_resumes(basis, runner, monkeypatch):
    job_id = new_job(basis[0], frozen(basis), budget_seconds=9)['id']
    lease = runner.claim()
    clock = [0.]
    timer = lambda: clock[0]
    monkeypatch.setattr(plan_service, 'time', SimpleNamespace(monotonic=timer))
    def road_factory(data):
        return TruckRoad(runner.settings, production_planning=True, timer=timer, limiter=object())
    monkeypatch.setattr(plan_service, 'SyntheticRoad', road_factory)
    def interrupt(body, road, *args, progress, **kwargs):
        def get(*args, **kwargs):
            clock[0] = 10.
            # Same meter as the heartbeat, exercised synchronously.
            progress({'stage': 'RUNNING'})
            with runner.sessions() as db:
                assert db.get(PlanningExecution, job_id).used_seconds == 7.
            clock[0] = 11.
        clock[0] = 7.
        road._http_client = SimpleNamespace(get=get, close=lambda: None)
        road._provider_get('mock', 'mock', {})
        assert road.io_seconds == 4.
        result = common_result(body)
        road.save_incumbent(result)
        runner.stop_event.set()
        return result
    monkeypatch.setattr(plan_service, 'optimize_deep', interrupt)
    runner.run(lease)
    runner.stop_event.clear()
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        assert state.checkpoint and state.used_seconds == 7.
        stopped = state.metered_at
    planning_process.release_joined_child(runner, (job_id, lease.generation), stopped)
    remaining = []
    def resume(body, road, seconds, *args, **kwargs):
        remaining.append(seconds)
        return common_result(body)
    monkeypatch.setattr(plan_service, 'optimize_deep', resume)
    runner.run(runner.claim())
    assert remaining == [2.]


@pytest.mark.parametrize('last,expected', [('A', False), ('B', True)])
def test_checkpoint_tracks_actual_producer_across_upgrades(basis, runner, monkeypatch, last, expected):
    build = ['A']
    monkeypatch.setattr(planning_execution, 'app_source_inventory', lambda: {'app_source_hash': build[0]})
    job_id = new_job(basis[0], frozen(basis), budget_seconds=120)['id']
    with runner.sessions() as db:
        admitted = db.get(PlanningExecution, job_id)
        original = admitted.identity_json, admitted.deadline
    observed = []
    def solve(body, road, *args, **kwargs):
        observed.append(road.resume_result is not None)
        result = common_result(body)
        if len(observed) <= 2:
            road.save_incumbent(result)
            runner.stop_event.set()
        return result
    monkeypatch.setattr(plan_service, 'optimize_deep', solve)
    for build_id in ('A', 'B', last):
        build[0] = build_id
        lease = runner.claim()
        runner.run(lease)
        runner.stop_event.clear()
        planning_process.release_joined_child(runner, (job_id, lease.generation), time.time())
    assert observed == [False, False, expected]
    with runner.sessions() as db:
        state = db.get(PlanningExecution, job_id)
        assert (state.identity_json, state.deadline) == original
        assert state.generation == 3 and state.used_seconds > 0
        assert db.get(PlanningJob, job_id).status == 'COMPLETED'
        assert state.recovery == ('REPRICED_WITH_NEW_ROADS' if expected else 'DISCARDED_CHECKPOINT_PRODUCER')


def _hung_worker(settings, shutdown, claims):
    engine = make_engine(settings)
    worker = PlanningRunner(engine, session_factory(engine), settings)
    worker.claim_reporter = claims.send
    assert worker.claim()
    while True:
        time.sleep(1)


@pytest.mark.parametrize('cancel', [False, True])
def test_supervisor_reaps_stuck_worker_then_runs_next_job(basis, runner, monkeypatch, cancel):
    client, snapshot = basis[0], frozen(basis)
    job = new_job(client, snapshot, wall_budget_seconds=60 if cancel else 3)
    runner.settings.planning_worker_process = True
    real_worker = planning_process.worker
    monkeypatch.setattr(planning_process, 'worker', _hung_worker)
    monkeypatch.setattr(planning_process, 'STOP_GRACE_SECONDS', .15)
    monkeypatch.setattr(planning_process, 'CANCEL_GRACE_SECONDS', .15)
    runner.start()
    try:
        end = time.monotonic() + 6
        while time.monotonic() < end:
            if client.get(f"/api/planning/jobs/{job['id']}").json()['status'] == 'RUNNING':
                break
            time.sleep(.04)
        child = runner.process
        assert child and child.is_alive()
        monkeypatch.setattr(planning_process, 'worker', real_worker)
        if cancel:
            assert client.post(f"/api/planning/jobs/{job['id']}/cancel").status_code == 200
        done = waited(client, job)
        assert done['error_code'] == ('CANCELLED' if cancel else 'WALL_BUDGET')
        assert not child.is_alive() and not done['plan_id']
        assert waited(client, new_job(client, snapshot, budget_seconds=3))['status'] == 'COMPLETED'
        with runner.sessions() as db:
            assert db.scalar(select(PlanVersion.job_id)) != job['id']
    finally:
        runner.close()


def test_worker_capacity_is_shared_and_can_be_disabled(basis, runner):
    client, snapshot = basis[0], frozen(basis)
    first = new_job(client, snapshot)['id']
    assert runner.claim() == first
    # A second scope, without any external requests or a second data source.
    with runner.sessions() as db:
        start_write(db, runner.engine)
        job = db.get(PlanningJob, first)
        other = PlanningJob(delivery_date='2026-11-12', snapshot_id=snapshot, kind=job.kind,
                            request=job.request, created_by=job.created_by, created_by_name=job.created_by_name)
        db.add(other)
        db.commit()
    second = PlanningRunner(runner.engine, runner.sessions, runner.settings)
    assert second.claim() is None
    runner.settings.planning_max_concurrent_jobs = 2
    assert second.claim() == other.id
    runner.settings.planning_max_concurrent_jobs = 0
    second.start()
    assert second.thread is None


def test_coordinator_and_workers_share_capacity_across_holes(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from contextvars import Context
    monkeypatch.setattr(route_parallel, '_resources', lambda: (8, 8192))
    monkeypatch.setattr(route_parallel, '_lock_root', lambda: tmp_path / 'slots')
    a, b, c = Context(), Context(), Context()
    def acquire(stack, n, details):
        assert stack.enter_context(route_parallel.coordinator())
        return stack.enter_context(route_parallel._slots(n, details))
    first, second, third = ExitStack(), ExitStack(), ExitStack()
    try:
        assert a.run(acquire, first, 3, {}) == 3
        assert b.run(acquire, second, 3, {}) == 3
        with route_parallel.coordinator() as admitted:
            assert not admitted
        a.run(first.close)
        details = {}
        assert c.run(acquire, third, 6, details) == 3
        assert details['concurrent_jobs'] == 2 and details['busy_workers'] == 3
    finally:
        for context, stack in ((a, first), (b, second), (c, third)):
            context.run(stack.close)
    monkeypatch.setattr(route_parallel, '_resources', lambda: (8, 500))
    with route_parallel.coordinator() as admitted, route_parallel._slots(8, {}) as children:
        assert admitted and not children
