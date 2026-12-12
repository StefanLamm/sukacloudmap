from collections import OrderedDict
import gzip
import json
from pathlib import Path
from types import SimpleNamespace
import os
import time

import pytest
from app.config import Settings
from app.planning_budget import RoundAllocator
from app.planning_trace import job_trace
from app.route_job import SearchContext
from app.route_retention import CandidateRetention, replay_frozen_stream
from app.routing_engine import normalize
from scripts.replay_planning_trace import replay_metrics
from test_current_selection import case, select
from test_route_columns import problem


def test_duplicate_burst_and_capacity_replacement_count_distinct_orders():
    a, b = [dict(vehicle_id='V0', task_ids=[key]) for key in ('a', 'b')]
    stream = [a] * 100 + [b]
    def compare(early):
        return replay_frozen_stream(stream, policies=['batch_dedup'], limit=1, batch_size=2,
            explicit_boundaries=True, early_dedup=early)['policies']['batch_dedup']
    assert compare(False)['candidates'] == [a]
    improved = compare(True)
    assert improved['candidates'] == [b]
    assert improved['diagnostics']['duplicate_observations'] == 99
    assert improved['diagnostics']['buffer_rejected_observations'] == 0

    context = SearchContext(None, None, {}, None)
    pool = CandidateRetention('batch_dedup', limit=1)
    rows = OrderedDict()
    for row in (a, b, b):
        pool.observe(row)
        context.merge(rows, pool, 'ROUND')
    assert list(rows.values()) == [b]
    assert context.counts(dict(routes=[b])) == dict(entered_order_events=2, replaced_order_events=1,
        retained_orders=1, final_orders_from_pool=1)
    assert pool.diagnostics()['entered_candidates'] == 2
    assert pool.diagnostics()['replaced_candidates'] == 1


def test_rolling_allocator_does_not_mix_currency_and_rates():
    a, b = ('A', 1), ('B', 1)
    scheduler = RoundAllocator([a, b])
    scheduler.observe(a, 20, 1, 0, 200, 0)
    scheduler.observe(b, 20, 0, 100, 100, 0)
    assert scheduler.choose(120, 4, True)[0] == a
    for _ in range(4):
        scheduler.observe(a, 1, 0, 12, 16, 0)
    scheduler.observe(b, 1, .01, 0, 100, 0)
    key, _, reason = scheduler.choose(120, 4, True)
    assert key == b and reason['profiles']['A/1']['gain_per_second'] == 0
    assert reason['profiles']['A/1']['valid_candidate_rate'] == .75


def test_parallel_refresh_requires_growth_connections_and_reserve():
    body, road = problem(n=4)
    budget = SimpleNamespace(seconds=100, compute=lambda: 20, elapsed=lambda: 30,
                             wall_seconds=130, control=lambda: None)
    context = SearchContext(budget, None, normalize(body), road)
    context.snapshot_count = 30
    road.stats = lambda: {'job_measured_directions': 31}
    assert context.refresh_reason(10) == 'LIMITED_ROAD_GROWTH'
    road.stats = lambda: {'job_measured_directions': 60}
    assert context.refresh_reason(10) == 'CONNECTED_KM_GROWTH'
    assert context.refresh_reason(99) == 'RESERVE'
    road.known_segment = lambda a, b: None
    assert context.refresh_reason(10) == 'NO_CONNECTED_KM_GROUP'
    assert not road.strict_reads


def test_private_trace_scope_expiry_replay_and_fail_closed(tmp_path):
    body, road, initial, others = case()
    selected, _ = select(body, road, initial, others)
    cfg = Settings(_env_file=None, environment='test', database_url='sqlite:///' + str(tmp_path/'test.db'))
    base = tmp_path/'planning-traces'
    base.mkdir(mode=0o700)
    old = base/'attempt-expired.jsonl.gz'
    old.touch()
    unrelated = base/'notes.txt'
    unrelated.touch()
    for f in (old, unrelated):
        os.utime(f, (1, 1))
    body['private_name'] = 'sensitive name'
    with job_trace(cfg, 'private-job', 3, body, road):
        trace = road.job_trace
        assert trace is not None
        first, last = [(r['vehicle_id'], tuple(r['task_ids'])) for r in selected['routes']]
        trace.batch([first], 'SEED')
        trace.batch([last], 'REPACK')
        trace.finish(road, selected, [], lambda: None)
    assert road.job_trace is None and not old.exists() and unrelated.exists()
    path, = base.glob('*.gz')
    assert 'private-job' not in path.name and path.stat().st_mode & 0o077 == 0
    records = gzip.decompress(path.read_bytes()).decode()
    for private in ('private-job', 'sensitive name', 'longitude', 'polyline', 'vehicle_id'):
        assert private not in records
    report = replay_metrics(body, path)
    assert report['total_fee'] == selected['total_fee'] and not report['confirmable']
    assert report['admitted'] == 2 and report['evicted'] == 1 and report['from_last_pool'] == 1
    assert report['directions'] == len(road._batch_receipts) > 4
    with pytest.raises(ValueError, match='快照'):
        replay_metrics({**body, 'private_name': 'wrong'}, path)
    with gzip.open(path, 'wt') as file:
        file.write('\n'.join(records.splitlines()[:-1]))
    with pytest.raises(ValueError, match='截断'):
        replay_metrics(body, path)


def test_archive_disabled_or_insecure_directory_does_not_affect_planning(tmp_path):
    base = tmp_path/'planning-traces'
    road = SimpleNamespace()
    cfg = Settings(_env_file=None, environment='development', database_url='sqlite:///' + str(tmp_path/'test.db'))
    with job_trace(cfg, 'a', 1, {}, road):
        assert not hasattr(road, 'job_trace')
    assert not base.exists()
    cfg.environment = 'test'
    base.symlink_to(tmp_path)
    with job_trace(cfg, 'a', 1, {}, road):
        assert not hasattr(road, 'job_trace')
    assert not list(tmp_path.glob('*.gz'))


def test_proposal_weight_only_changes_native_optional_prizes(monkeypatch):
    from copy import deepcopy
    from app import route_pyvrp_runtime as runtime
    from test_pyvrp_runtime import model_group, ALL_DIRECTIONS
    data = model_group()
    data['tasks']['a']['common_unit_price'] = None
    original = deepcopy(data)
    wire = []

    def inspect(directory, check, deadline):
        wire.append(runtime._read_json(directory/'request.json'))
        return 1
    monkeypatch.setattr(runtime, '_run_worker', inspect)
    for percent in (100, 110, 90, 101.5, True, 1000):
        runtime.generate(data, ALL_DIRECTIONS, seed=0, seconds=1, control=lambda: None,
                         prize_percent=percent)
    assert len(wire) == 3 and data == original
    assert all(payload['clients'][0][-1] is None for payload in wire)
    assert [payload['clients'][1][-1] for payload in wire] == [500000, 550000, 450000]
    assert all(payload['meter_cost'] == 29 for payload in wire)


def test_km_group_rotation_serves_remaining_exposure_then_unvisited():
    from app.route_deep import baseline_result
    from app.route_pyvrp_tail import _compatible_groups
    from app.planning_content import content_hash
    body, road = problem(n=5)
    body['quotes']['B'] = {'mode': 'KM', 'per_km': '2'}
    body['quotes']['C'] = {'mode': 'KM', 'per_km': '3'}
    for index in (2, 3):
        body['tasks'][index].update(quote_id='B', common_unit_price='60')
    body['tasks'][4].update(quote_id='C', common_unit_price='900')
    data = normalize(body)
    first = next(iter(data['tasks'].values()))
    def group(visited):
        selected = _compatible_groups(body, data, baseline_result(data),
                                      lambda scoped: None, lambda: None, visited)
        return set(selected[1]['tasks'])
    assert group(set()) == {'0', '1'}
    assert group({content_hash((first['warehouse_id'],first['signature']))}) == {'2', '3'}


def test_search_wall_guard_stops_without_consuming_proof_reserve(monkeypatch):
    from app.route_deep import _Budget, _optional_refinement, baseline_result
    from app.route_experiments import DeepExperiments
    from app.routing_engine import StopSearch
    body, road = problem(n=3)
    data = normalize(body)
    road.deep_experiments = DeepExperiments(joint_reoptimization=True, stage_budget_reservation=True)
    budget = _Budget(road, 100, lambda: False, 60)
    budget.search_reserve = 10
    clock = [48.]
    monkeypatch.setattr(budget, 'elapsed', lambda: clock[0])
    def refine(search, **kwargs):
        assert search.seconds <= 2 and search.wall_limit <= 2
        clock[0] = 50.
        search.control()
        pytest.fail('Search crossed the proof reserve')
    monkeypatch.setattr('app.route_joint_reoptimization.reoptimize_joint_routes', refine)
    with pytest.raises(StopSearch) as exc:
        _optional_refinement(data, road, baseline_result(data), budget, 0, lambda: False, 'joint')
    assert exc.value.reason == 'SEARCH_WALL_RESERVE'
    budget.search_reserve = 0
    budget.control()
