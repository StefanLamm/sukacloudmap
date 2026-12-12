"""Road-free rejection, consistent pricing, and verification independent of scoring."""
from copy import deepcopy

import pytest

from app import routing_engine as engine
from app.auto_dedicated import allocate_dedicated
from app.route_metrics import evaluate_candidate
from test_route_metrics import instance
from test_route_neighborhood import problem


@pytest.mark.parametrize('ids, expected', [
    (['S0'], 'DELIVERY_MODE_CONFLICT'),
    (['S1', 'S1'], 'TASK_COVERAGE'),
    (['absent'], 'UNKNOWN_TASK'),
    ([], 'EMPTY_ROUTE'),
])
def test_unusable_route_is_rejected_before_reading_metrics_or_collecting_roads(ids, expected):
    body, road = instance(1, n=2)
    body['tasks'][0]['delivery_mode'] = 'COMMON_ONLY'
    data = engine.normalize(body)
    estimate = evaluate_candidate(data, 'V0', ids, road)
    actual = engine.evaluate_route(data, 'V0', ids, road)
    assert estimate['errors'] == actual['errors']
    assert expected in {issue['code'] for issue in actual['errors']}
    assert actual['task_ids'] == ids
    assert actual['fee'] is estimate['fee'] is None
    assert road.strict_reads == road.metric_reads == 0


def test_surcharge_computed_once_per_evaluation_and_verified_independently(monkeypatch):
    body, road = instance(1, 'KM_REGION', 'PER_STORE', n=1)
    quote = body['quotes']['Q']
    quote['per_km'] = '1.004'
    quote['region_surcharge']['amount'] = '0.004'
    road.rows['W', 'S0'] = dict(meters=1000, seconds=60)
    data = engine.normalize(body)
    original = engine.regional_extra
    calls = []

    def observe(quote, tasks):
        calls.append([t['id'] for t in tasks])
        return original(quote, tasks)

    monkeypatch.setattr(engine, 'regional_extra', observe)
    estimate = evaluate_candidate(data, 'V0', ['S0'], road)
    assert calls == [['S0']]
    actual = engine.evaluate_route(data, 'V0', ['S0'], road)
    assert calls == [['S0']] * 2
    # Rounding the surcharge before adding it would undercharge this line.
    assert actual['fee'] == estimate['fee'] == '1.01'
    assert actual['regional_surcharge'] == '0.00'
    result = engine.assemble(data, [actual], [], [])
    assert result['check']['valid'] and calls == [['S0']] * 3


@pytest.mark.parametrize('scope, field, value, code', [
    ('common', 'unit_price', '1', 'COMMON_PRICE'),
    ('route', 'regional_surcharge', '500.00', 'FEE_PROOF'),
    ('route', 'seconds', 1, 'TIME_PROOF'),
    ('route', 'departure_at', '', 'TIME_PROOF'),
    ('route', 'arrival_end_at', '', 'TIME_PROOF'),
    ('stop', 'pieces', 100, 'STOP_PROOF'),
    ('stop', 'segment_meters', 5, 'STOP_PROOF'),
    ('stop', 'segment_seconds', 9, 'STOP_PROOF'),
    ('stop', 'wait_seconds', 42, 'TIME_PROOF'),
    ('stop', 'unload_minutes', 2, 'TIME_PROOF'),
])
def test_verifier_rejects_inconsistent_details_even_if_totals_match(scope, field, value, code):
    body, road = problem(n=3)
    data = engine.normalize(body)
    route = engine.evaluate_route(data, 'V0', ['0', '1'], road)
    result = engine.assemble(data, [route], ['2'], [])
    assert result['check']['valid']
    row = {'common': result['common'][0], 'route': route, 'stop': route['stops'][0]}[scope]
    assert row[field] != value
    row[field] = value
    original = deepcopy(result)
    proof = engine.check_result(data, result)
    assert not proof['valid'] and code in {issue['code'] for issue in proof['issues']}
    assert result == original


def test_large_automatic_draft_keeps_missing_quote_unassigned_and_prices_other_stores():
    body, road = problem(n=7)
    body['tasks'][0]['quote_id'] = None
    draft = dict(routes=[], common_ids=[], unassigned_ids=[],
                 auto_dedicated_ids=[t['id'] for t in body['tasks']])
    result = allocate_dedicated(body, draft, road)
    assert [row['task_id'] for row in result['unassigned']] == ['0']
    assert not result['common'] and not result['confirmable'] and not result['check']['valid']
    assert sorted(i for r in result['routes'] for i in r['task_ids']) == list('123456')
    assert 'AUTO_DEDICATED_UNASSIGNED' in {e['code'] for e in result['check']['issues']}
