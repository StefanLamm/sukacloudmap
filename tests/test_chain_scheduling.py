"""Synthetic checks for KM direction priority and whole-order cost feedback."""
from types import SimpleNamespace

import pytest

from app.route_edge_discovery import _KmGapOrder, collect_promising_edges, compatible_edge_proposals
from app.route_edge_yield import EdgeYield
from app.route_verification import complete
from app.routing_engine import normalize
from test_edge_discovery import measured_problem, Road
from test_route_columns import problem, plan


@pytest.mark.parametrize('success', [True, False])
def test_directed_chain_continues_until_closed_or_failed(success):
    data = measured_problem(5)
    points = {**data['warehouses'], **data['tasks']}
    first = (('W', '0'), ('0', '1'), ('1', '2'))
    second = (('W', '3'), ('3', '4'))
    proposals = [(a, b, 'V0') for a, b in (first[0], *second, *first[1:])]
    details = {}
    order = _KmGapOrder(data, proposals, [first, second], lambda a, b: None, points,
                        lambda: None, details, set(), dynamic=True, chain_scheduling=True)
    seen = []
    for row in proposals:
        edge = order.next(*row)[:2]
        seen.append(edge)
        order.observed(edge, available=success or edge != first[0], queried=True)
    assert set(seen) == set(first + second)
    assert seen[:3] == list(first) if success else seen[:3] == [first[0], *second]
    assert details['chain_followups'] >= 1
    assert details['chain_failures'] == int(not success)
    assert details['km_paths_with_all_directions_added'] == 1 + success


@pytest.mark.parametrize('exchange', [True, False])
def test_replacement_prices_displaced_orders_without_idle_car(exchange):
    body, road = problem(n=4, cars=2 if exchange else 1, capacity=2)
    routes = [('V0', ['0', '2'])]
    if exchange:
        routes.append(('V1', ['1', '3']))
    incumbent = plan(body, road, routes)
    data = normalize(body)
    road.settings = SimpleNamespace(road_qps=3)
    road.deep_experiments = SimpleNamespace(chain_scheduling=True)
    kept, details = [], {}
    feedback = EdgeYield(data, road, incumbent, kept.append, details, None, lambda: None)
    paths = [(('W', '0'), ('0', '1'))]
    for _ in range(8):
        feedback.observe(paths)
    assert complete(data, kept[0])
    assert kept[0]['total_fee'] == ('22.00' if exchange else '211.00')
    assert details['exchange_gains' if exchange else 'replacement_gains'] == 1
    assert details['fee_reduction'] == ('198.00' if exchange else '99.00')


def test_chain_scheduling_never_uses_historical_ranking_or_new_direction_slots():
    data = measured_problem(20)
    data['tasks']['3']['common_unit_price'] = None
    road = Road()
    road.deep_experiments = SimpleNamespace(chain_scheduling=True)
    road.ranking_hint = lambda *_: pytest.fail('no historical hints')
    seen = []
    road.segment = lambda v, a, b, at: seen.append((a['id'], b['id']))
    report = collect_promising_edges(data, road, lambda: None)
    original = [(a, b) for a, b, _ in compatible_edge_proposals(data)]
    assert len(set(seen)) == len(seen) == len(original)
    assert set(seen) == set(original)
    assert all((b == '3') == (d == '3') for (_, b), (_, d) in zip(original, seen))
    assert report['direction_order'] == 'KM_CHAIN_CLOSURE'
    assert report['chain_followups'] > 0


def test_measured_yield_prioritizes_late_profitable_chain_over_flat_prefixes():
    body, road = problem(n=4, cars=1, capacity=2)
    road.settings = SimpleNamespace(road_qps=3)
    road.deep_experiments = SimpleNamespace(chain_scheduling=True)
    kept = []
    feedback = EdgeYield(normalize(body), road, plan(body, road), kept.append, {}, None, lambda: None)
    paths = [(('W', '1'), ('1', '2'))] * 9 + [(('W', '0'), ('0', '1'))]
    for _ in range(8):
        feedback.observe(paths)
    assert kept[0]['total_fee'] == '211.00'
