"""Directed, sealed, same-job measurements. No external service or customer data."""
from types import SimpleNamespace

import pytest

from app.plan_service import verify_deep_result
from app.route_verification import validate_driving, complete, recipe
from app.routing_engine import normalize, StopSearch
from test_pyvrp_receipt_index import raw, setup
from test_route_columns import plan, problem


def case(indexed=True, missing=False):
    body, matrix = problem(capacity=2)
    body['source'] = 'FROZEN'
    for n, point in enumerate([*body['warehouses'], *body['tasks']]):
        point.update(crs='GCJ02', longitude=117 + n / 100, latitude=31.)
    road, _ = setup(indexed=False)
    road.deep_experiments = SimpleNamespace(current_receipts=indexed)
    road.call_limit = None
    road.settings = SimpleNamespace(road_calls_enabled=True)
    road.stats = lambda: {'calls': road.calls, 'failures': 0}
    road.known_segment = lambda a, b: matrix.known_segment(a, b)
    points = {p['id']: p for p in [*body['warehouses'], *body['tasks']]}
    for (a, b), values in matrix.matrix.items():
        if (a, b) in [('0', '2'), ('1', '3')]:
            values['meters'] = 40000
        if missing and (a, b) == ('0', '1'):
            continue
        road._seal_batch_receipt(*raw(road, points[a], points[b], values['meters']))
    road.calls = len(road._batch_receipts)
    initial = plan(body, matrix, [('V0', ['0', '2']), ('V1', ['1', '3'])])
    others = [plan(body, matrix, [('V0', ids)]) for ids in (['0', '1'], ['2', '3'])]
    assert all(float(other['total_fee']) > float(initial['total_fee']) for other in others)
    return body, road, initial, [recipe(other) for other in others]


def select(body, road, initial, others, enabled=True, guard=lambda: None):
    result, details = validate_driving(body, road, initial, [], cancelled=lambda: False,
        control=lambda: None, repair_control=guard, progress=lambda _: None, selection_seconds=2,
        complete_recipes=others, current_receipts=enabled)
    assert details['actual_calls'] == 0 and details['selected_subset_of_collected']
    assert complete(normalize(body), result)
    details.update(network_started_at=details["started_at"], network_finished_at=details["finished_at"])
    result['algorithm'] = {'final_validation': details}
    verify_deep_result(body, result, road)
    return result, details


@pytest.mark.parametrize('indexed', [False, True])
def test_more_expensive_wholes_can_recombine_without_new_calls(indexed):
    args = case(indexed)
    assert select(*args, enabled=False)[0]['total_fee'] == '100.00'
    result, details = select(*args)
    assert result['total_fee'] == '22.00'
    assert details['whole_plan_comparisons'] == 0
    assert details['selection_scope'] == 'ALL_CURRENT_JOB_DIRECTIONS'
    assert details['selected_provider_count'] == 4
    assert details['source_count'] == details['reused_job_directions'] < args[1].calls
    assert details['selection_stats']['complete_recipes_missing_metrics'] == 0


def test_missing_direction_cannot_be_borrowed_from_hint_or_reverse():
    args = case(missing=True)
    result, details = select(*args)
    assert result['total_fee'] == '100.00'
    assert details['selection_stats']['complete_recipes_missing_metrics'] >= 1


def test_stop_keeps_verified_allocation():
    def guard():
        raise StopSearch('VALIDATION_PROOF_RESERVE')
    value, details = select(*case(), guard=guard)
    assert value['total_fee'] == '100.00'
    assert details['optional_stop_reason'] == 'VALIDATION_PROOF_RESERVE'


def test_metric_projection_is_lazy_and_coordinate_free(monkeypatch):
    _, road, *_ = case()
    monkeypatch.setattr(road, 'batch_receipt', lambda _: pytest.fail('eager geometry'))
    rows = list(road.iter_batch_metrics())
    assert len(rows) == road.calls
    assert all(set(row) == {'provider_key', 'meters', 'seconds', 'received_at', 'evidence_hash'} for row in rows)
    assert [r['provider_key'] for r in rows] == list(road._batch_receipts)
    road.fresh_only = False
    assert not list(road.iter_batch_metrics())


def test_untrusted_improvement_from_selector_must_rebind_every_selected_segment(monkeypatch):
    body, road, initial, others = case(missing=True)
    _, matrix = problem(capacity=2)
    forged = plan(body, matrix, [('V0', ['0', '1']), ('V1', ['2', '3'])])
    assert forged['total_fee'] == '22.00'
    monkeypatch.setattr('app.route_columns.select_portfolio', lambda *_a, **_kw: forged)
    result, details = select(body, road, initial, others)
    assert result['total_fee'] == '100.00'
    assert details['optional_stop_reason'] == 'RECEIPT_REBIND_FAILED'
