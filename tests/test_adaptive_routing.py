"""Offline opportunity and stopping regressions for V0.20."""
from decimal import Decimal

import pytest

import app.route_adaptive_cycles as cycles
from app.route_experiments import DeepExperiments
from app.route_joint_reoptimization import reoptimize_joint_routes
from app.routing_engine import StopSearch, check_result
from test_route_adaptive_cycles import generator
from test_route_columns import problem
from test_route_joint_reoptimization import five_line_ring, prepared


def test_adaptive_widest_scope_reaches_five_way_exchange_in_one_attempt():
    body, road, initial = five_line_ring()
    road.deep_experiments = DeepExperiments(adaptive_neighborhoods=True)
    search, _ = prepared(body, road, initial)
    report = reoptimize_joint_routes(search, seconds=3, native=False, max_neighborhoods=1)
    assert report['neighborhoods'][0]['thawed_routes'] == 5
    assert search.best['total_fee'] == '55.00'
    assert check_result(search.data, search.best)['valid']


@pytest.mark.parametrize('seconds,expected', [(1000, 16), (2000, 24), (3000, 32)])
def test_idle_km_activates_long_prefix_despite_another_active_quote(seconds, expected):
    body, road = problem(n=17, cars=2, capacity=16, common='10')
    body['quotes']['B'] = {'mode':'BASE_STOPS', 'base_price':'2', 'included_stops':1, 'extra_stop_price':'2'}
    body['tasks'][-1].update(quote_id='B', common_unit_price=None)
    # The trip costs 135 + 1 per additional stop. Even 14 stops lose money.
    for (a, b), edge in road.matrix.items():
        edge['meters'] = 135000 if a == 'W' else 1000
    road.deep_experiments = DeepExperiments(adaptive_neighborhoods=True)
    search, initial = prepared(body, road, [('V0',['16'])])
    search.job_budget_seconds = seconds
    report = reoptimize_joint_routes(search, seconds=3, native=False, max_neighborhoods=1)
    scope = report['neighborhoods'][0]
    assert report['max_common'] == expected
    assert scope['idle_only'] and scope['related_common_tasks'] == 16
    assert scope['prefix_growth']['max_depth'] == 16
    assert scope['prefix_growth']['unprofitable_prefixes'] >= 14
    assert initial['total_fee'] == '162.00' and search.best['total_fee'] == '152.00'
    assert check_result(search.data, search.best)['valid']


def test_both_warehouses_visit_all_distinct_km_sizes():
    body, road = problem(n=10, cars=10, capacity=1, common=None)
    body['warehouses'].append({**body['warehouses'][0], 'id':'X'})
    for i in range(5,10):
        body['tasks'][i]['warehouse_id'] = body['vehicles'][i]['warehouse_id'] = 'X'
        road.matrix['X',str(i)] = dict(road.matrix['W',str(i)])
    road.deep_experiments = DeepExperiments(adaptive_neighborhoods=True)
    search, _ = prepared(body, road, [('V'+str(i), [str(i)]) for i in range(10)])
    report = reoptimize_joint_routes(search, seconds=4, native=False, max_neighborhoods=8)
    for group in range(2):
        assert {n['thawed_routes'] for n in report['neighborhoods'] if n['group_index']==group} == {2,3,4,5}
    assert check_result(search.data, search.best)['valid']


def test_cost_only_has_no_false_full_certificate_or_unnecessary_beam(monkeypatch):
    body, road = problem(n=2, cars=1, capacity=2)
    search, _ = prepared(body, road, [('V0',['0','1'])])
    monkeypatch.setattr(search, 'beam_pack', lambda: pytest.fail('Unnecessary beam'))
    search.pack(cost_only=True)
    d = search.pack_diagnostics[-1]
    assert d['cost_candidate_pool_optimal'] and not d['candidate_pool_optimal']
    assert not d['beam_called'] and not d['distance_optimal_for_coverage_and_cost']
    assert d['objective_order'] == ['unassigned', 'total_fee_cents']


def test_batching_stagnation_rotation_and_tail_proof(monkeypatch):
    body, road = problem(n=12, cars=1, capacity=12, common='1')
    body['quotes']['R'] = {'mode': 'KM', 'per_km':'2'}
    for task in body['tasks'][6:]:
        task['quote_id'] = 'R'
    road.deep_experiments = DeepExperiments(adaptive_expansion=True)
    flushes = []
    road.flush_candidates = lambda: flushes.append(True)
    search, initial = prepared(body, road, [])
    calls = []
    def propose(data, n):
        ids = sorted(data['tasks'])
        return [{'vehicle_id':'V0','task_ids':[ids[(n-1)//3 % len(ids)]]}]
    monkeypatch.setattr(cycles,'generate_ortools_candidates',generator(calls, propose))
    report = cycles.expand_candidate_cycles(search)
    assert report['stop_reason'] == 'STAGNATION'
    assert len(flushes) == len(calls) < 64
    assert {len(call['tasks']) for call in calls} == {6,12}
    assert len({call['strategy'] for call in calls}) == 3
    assert 0 < report['intermediate_selections'] < sum(bool(r['changed_pool_columns']) for r in report['cycles'])
    assert all(r['selection']['details']['cost_only'] for r in report['cycles'] if r['selection_runs'])
    assert not report['final_selection']['details']['cost_only']
    assert search.best == initial


def test_adaptive_tail_solves_complementary_mandatory_orders(monkeypatch):
    body, road = problem(n=4, cars=2, capacity=2, common=None)
    road.deep_experiments = DeepExperiments(adaptive_expansion=True)
    search, initial = prepared(body, road, [('V0',['0','2']), ('V1',['1','3'])])
    orders = [('V0',['0','1']), ('V1',['2','3'])]
    monkeypatch.setattr(cycles,'generate_ortools_candidates',generator([],
        lambda data,n: [{'vehicle_id':orders[n-1][0], 'task_ids':orders[n-1][1]}]))
    report = cycles.expand_candidate_cycles(search, max_cycles=2)
    assert report['intermediate_selections'] == 0
    assert Decimal(report['final_selection']['fee_reduction']) == Decimal('198')
    assert initial['total_fee']=='220.00' and search.best['total_fee']=='22.00'
    assert check_result(search.data, search.best)['valid']


def test_cancel_never_starts_tail_selection(monkeypatch):
    body, road = problem()
    road.deep_experiments = DeepExperiments(adaptive_expansion=True)
    search, _ = prepared(body, road, [])
    original = search.control
    monkeypatch.setattr(search,'pack',lambda **kwargs: pytest.fail('No pack after cancellation'))
    def stop(*args, **kwargs):
        kwargs['on_batch']([{'vehicle_id':'V0','task_ids':['0']}])
        raise StopSearch('CANCELLED')
    monkeypatch.setattr(cycles,'generate_ortools_candidates',stop)
    with pytest.raises(StopSearch, match='CANCELLED'):
        cycles.expand_candidate_cycles(search)
    assert search.control == original


def test_adaptive_cold_prefix_can_first_save_beyond_basic_scope():
    body, road = problem(n=19, cars=1, capacity=19, common='10')
    # At 16 stops 146 + 15 > 160. At 17 stops 146 + 16 < 170.
    for (origin, dest), edge in road.matrix.items():
        edge['meters'] = 146000 if origin == 'W' else 1000
    road.deep_experiments = DeepExperiments(adaptive_neighborhoods=True)
    search, _ = prepared(body, road, [])
    search.job_budget_seconds = 1000
    report = reoptimize_joint_routes(search, seconds=8, max_neighborhoods=1, native=False)
    assert report['max_common'] == 16 and report['prefix_growth']['max_depth'] == 19
    assert report['neighborhoods'] and search.best['total_fee'] == '164.00'
    assert check_result(search.data, search.best)['valid']


@pytest.mark.parametrize('mode', ['joint','cycles'])
def test_search_reserve_returned_by_native_is_propagated(monkeypatch, mode):
    body, road = problem(n=9, cars=1, capacity=9, common='2')
    road.deep_experiments = DeepExperiments(adaptive_neighborhoods=True, adaptive_expansion=True)
    search, _ = prepared(body, road, [])
    original = search.control
    def stopped(*args, **kwargs):
        return [], {'stop_reason':'SEARCH_WALL_RESERVE'}
    monkeypatch.setattr(cycles, 'generate_ortools_candidates', stopped)
    monkeypatch.setattr('app.route_ortools.generate_ortools_candidates', stopped)
    with pytest.raises(StopSearch, match='SEARCH_WALL_RESERVE'):
        if mode == 'joint':
            reoptimize_joint_routes(search, seconds=4, max_neighborhoods=1)
        else:
            cycles.expand_candidate_cycles(search)
    assert search.control == original


def test_intermediate_selection_cannot_borrow_tail_reserve(monkeypatch):
    body, road = problem(n=3, cars=1, capacity=3, common='1')
    road.deep_experiments = DeepExperiments(adaptive_expansion=True)
    search, _ = prepared(body, road, [])
    left = [10.]
    monkeypatch.setattr(search,'remaining',lambda: left[0])
    def propose(data,n):
        if n == 2:
            left[0] = 2.15
        return [{'vehicle_id':'V0', 'task_ids':[str(n-1)]}]
    monkeypatch.setattr(cycles,'generate_ortools_candidates', generator([],propose))
    calls = []
    def pack(**kwargs):
        calls.append(kwargs)
        if kwargs.get('cost_only'):
            assert left[0] * kwargs['selection_share'] <= .15
            left[0] = 2.
    monkeypatch.setattr(search,'pack',pack)
    report = cycles.expand_candidate_cycles(search, max_cycles=4)
    assert report['stop_reason'] == 'TAIL_RESERVE'
    assert len(calls) == 2 and not calls[-1].get('cost_only')
