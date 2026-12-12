"""Spawn real processes using only frozen in-memory fixtures and temporary locks."""
from concurrent.futures import ThreadPoolExecutor
import multiprocessing as mp
from threading import Barrier
from time import monotonic, sleep

import pytest

import app.route_parallel as parallel
from app.route_columns import select_portfolio
from app.routing_engine import StopSearch, check_result, normalize
from test_route_columns import problem, plan


@pytest.fixture(autouse=True)
def private_slots(tmp_path, monkeypatch):
    monkeypatch.setattr(parallel, '_resources', lambda: (8, 4096))
    monkeypatch.setattr(parallel, '_lock_root', lambda: tmp_path / 'slots')


def broken(output, data, matrix, generation, strategy, seed, deadline, incumbent):
    if strategy == 'PREFIX':
        import os
        os._exit(11)
    signature = data['tasks']['0']['signature']
    output.send(('rows', generation, [('V0', ('0', '1'), signature, '0.00')] * 2))
    output.send(('done', generation, {'missing': []}))


def stale(output, data, matrix, generation, strategy, seed, deadline, incumbent):
    output.send(('rows', 'old_generation', []))


def late(*args):
    sleep(8)


def run(body, road, *, control=lambda: None, **kwargs):
    details, checked = {}, []
    rows = parallel.collect_parallel(normalize(body), road, seed=123, best=plan(body, road),
        publish=checked.append, details=details, control=control, **kwargs)
    return rows, details, checked


def test_real_generators_and_joint_selection_use_current_prices_and_physical_cars():
    body, road = problem(capacity=2)
    rows, details, checked = run(body, road, seconds=6, requested=2)
    assert {w['source'] for w in details['workers']} == {'PREFIX', 'GUIDED_LOCAL_SEARCH'}, details
    assert len({w['pid'] for w in details['workers']}) == 2
    assert all(w['cpu_seconds'] >= 0 and w['peak_rss_bytes'] > 0 for w in details['workers'])
    assert details['generated'] >= details['priced'] >= details['admitted'] == len(rows) > 0
    assert details['verified_improvements'] == len(checked) > 0
    assert all(check_result(normalize(body), result)['valid'] for result in checked)
    assert sorted({r['seed'] for r in rows})
    assert len({(r['vehicle_id'], tuple(r['task_ids'])) for r in rows}) == len(rows)
    road.parallel_orders = {tuple(r['task_ids']) for r in rows}
    selected = select_portfolio(body, road, [plan(body, road)], candidate_recipes=rows, seconds=3)
    assert selected['algorithm']['parallel_orders_in_model'] >= 2
    assert selected['total_fee'] == '22.00'
    assert len({r['vehicle_id'] for r in selected['routes']}) == 2
    assert check_result(normalize(body), selected)['valid']


def test_crash_does_not_drop_other_proposals_or_trust_a_worker_amount():
    rows, details, checked = run(*problem(), seconds=3, worker=broken, requested=2)
    assert details['serial_fallback'] and details['worker_failures'] == 1
    assert details['rejected']['DUPLICATE'] == 1
    assert len(rows) == 1 and rows[0]['retention_fee'] == '11.00'
    assert checked[0]['total_fee'] == '211.00'


@pytest.mark.parametrize('worker,reason', [(stale, 'WORKER_FAILED_OR_STALE'), (late, 'LATE_RESULT')])
def test_stale_or_late_proposals_are_never_adopted(worker, reason):
    before = mp.active_children()
    rows, details, checked = run(*problem(), seconds=1 if worker is late else 5, worker=worker, requested=2)
    assert not rows and not checked
    assert details['stop_reason'] == reason
    assert not set(mp.active_children()) - set(before)


def test_stop_signal_reaps_all_workers_before_return():
    before = mp.active_children()
    started = monotonic()
    def cancel():
        if monotonic() - started > .25:
            raise StopSearch('CANCELLED')
    with pytest.raises(StopSearch, match='CANCELLED'):
        run(*problem(), seconds=5, worker=late, control=cancel)
    assert monotonic() - started < 2
    assert not set(mp.active_children()) - set(before)


def test_machine_slots_are_shared_between_jobs_and_released(monkeypatch):
    assert parallel.resource_limit(8, cores=12, memory_mb=8192, jobs=2, threads=2) == 2
    assert parallel.resource_limit(8, cores=12, memory_mb=600) == 0
    monkeypatch.setattr(parallel, '_resources', lambda: (4, 8192))
    barrier = Barrier(2)
    def reserve():
        with parallel._slots(3, {}) as n:
            barrier.wait(timeout=3)
            return n
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(pool.map(lambda _: reserve(), range(2))) == 3
    with parallel._slots(3, {}) as n:
        assert n == 3
    monkeypatch.setattr(parallel, '_resources', lambda: (2, 8192))
    rows, details, checked = run(*problem(), seconds=3)
    assert not rows and not checked and details['stop_reason'] == 'RESOURCE_LIMIT'


def changed_direction(output, data, matrix, generation, strategy, seed, deadline, incumbent):
    signature = data['tasks']['0']['signature']
    output.send(('rows', generation, [('V0', ('0', '1'), signature, '11.00')]))
    output.send(('done', generation, {'missing': [(('2', '0'), 3)]}))


def test_changed_matrix_rejects_old_receipts_and_parent_merges_missing_directions(monkeypatch):
    from types import SimpleNamespace
    body, road = problem()
    snapshot = parallel._snapshot
    def drift(*args):
        original = snapshot(*args)
        road.matrix['0', '1']['seconds'] += 1
        return original
    monkeypatch.setattr(parallel, '_snapshot', drift)
    del road.matrix['2', '0']
    road.production_planning = True
    road.settings = SimpleNamespace(road_calls_enabled=True)
    calls = []
    def collect(car, a, b, departure):
        calls.append((a['id'], b['id']))
        road.matrix[a['id'], b['id']] = {'meters': 2, 'seconds': 1}
    road.segment = collect
    rows, details, checked = run(body, road, worker=changed_direction, seconds=4, requested=2)
    assert not rows and not checked and details['rejected']['STALE_DIRECTION'] == 1
    assert calls == [('2', '0')] and details['new_directions'] == 1


def test_checkpoint_failure_is_not_downgraded_to_an_optional_solver_failure():
    body, road = problem()
    def lost_lease(result):
        raise RuntimeError('lease lost')
    with pytest.raises(RuntimeError, match='lease lost'):
        parallel.collect_parallel(normalize(body), road, seconds=4, seed=123, best=plan(body, road),
            publish=lost_lease, control=lambda: None, details={}, worker=changed_direction, requested=2)


def test_two_simultaneous_plans_do_not_share_prices_or_generations():
    def solve(rate):
        body, road = problem()
        body['quotes']['Q']['per_km'] = str(rate)
        rows, details, checked = run(body, road, seconds=5, requested=2, worker=changed_direction)
        return rows[0]['retention_fee'], details['generation'], checked[0]['total_fee']
    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(solve, (1, 2))
    assert first[1] != second[1]
    assert first[::2] == ('11.00', '211.00')
    assert second[::2] == ('22.00', '222.00')


def test_disabled_parallel_and_reoptimization_flags_retain_serial_entry(monkeypatch):
    from types import SimpleNamespace
    from app.route_deep import optimize_deep
    from test_route_deep import stub_rounds
    body, road = problem(n=9)
    road.settings = SimpleNamespace(planning_parallel_search=False, planning_joint_reoptimization=False)
    stub_rounds(monkeypatch, [plan(body, road)])
    result = optimize_deep(body, road, 1)
    stages = {r['stage']: r for r in result['algorithm']['stages']}
    for name in ('PARALLEL_SEARCH', 'JOINT_REOPTIMIZATION'):
        assert stages[name]['details']['stop_reason'] == 'SWITCH_DISABLED'
    assert check_result(normalize(body), result)['valid']
