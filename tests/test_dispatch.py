"""Manual dispatch on fixed receipts, isolated UAT grids and mocked provider failures."""
import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import func, select

from app.api import ApiError
from app.dispatch_api import _reusable
from app.dispatch_service import (DispatchLocks, allocate_dispatch, insertion_options,
                                  preview_dispatch, validate_dispatch)
from app.models import PlanningJob, PlanVersion
from app.road_service import FixtureRoad, SyntheticRoad, TruckRoad, load_fixture
from app.routing_engine import StopSearch, normalize, recalculate
from app.vendor_roads import DRIVING, TRUCK
from test_plan_api import frozen, new_job, plan
from test_planning_worker_lifecycle import runner
from test_stage4 import basis


def _draft(lines, common=(), pending=(), automatic=()):
    return dict(routes=[dict(vehicle_id=v, task_ids=list(ids)) for v, ids in lines.items()],
                common_ids=list(common), unassigned_ids=list(pending), auto_dedicated_ids=list(automatic))


def _fixture(cars=1):
    body = load_fixture('MIXED_56')
    for i in range(1, cars):
        body['vehicles'].append({**body['vehicles'][0], 'id': 'V1' + str(i)})
    return body


def test_recommendation_compares_both_vehicles_and_prioritizes_feasible_even_when_costlier():
    body = _fixture(2)
    draft = _draft({'V10': 'B', 'V11': 'A'}, 'CD')
    args = (draft, DispatchLocks(), 'A', 'V10')
    a, b = insertion_options(normalize(body), *args, FixtureRoad(body))['items']
    assert a['position'] == 1 and a['delta_fee'] == '-8.00' and a['delta_meters'] == -4000
    assert b['position'] == 2 and b['delta_fee'] == '-4.00' and b['delta_meters'] == -2000
    body['tasks'][1]['latest_arrival_at'] = '2026-11-11T08:25:00+08:00'
    feasible, late = insertion_options(normalize(body), *args, FixtureRoad(body))['items']
    assert feasible['position'] == 2 and feasible['feasible']
    assert late['position'] == 1 and not late['feasible'] and 'B 到店超时 9 分钟' in late['notice']


def test_recommendation_credits_common_fee_and_never_claims_unknown_savings():
    body = _fixture()
    draft = _draft({'V10': 'B'}, 'ACD')
    args = (draft, DispatchLocks(), 'A', 'V10')
    def recommend():
        return insertion_options(normalize(body), *args, FixtureRoad(body))['items'][0]
    assert recommend()['delta_fee'] == '-52.00'
    body['tasks'][0]['common_unit_price'] = None
    assert recommend()['delta_fee'] is None
    body['vehicles'][0]['max_pieces'] = 8
    road = FixtureRoad(body)
    rejected = insertion_options(normalize(body), *args, road)['items'][0]
    assert not rejected['feasible'] and '超出 2 件' in rejected['notice'] and road.misses == 0


@pytest.mark.parametrize('locks', [{'vehicle': ['A']}, {'order': ['A']}, {'routes': ['V10']}, {'routes': ['V11']}])
def test_recommendation_cannot_cross_a_locked_boundary(locks):
    body = _fixture(2)
    draft = _draft({'V10': 'B', 'V11': 'A'}, 'CD')
    road = FixtureRoad(body)
    with pytest.raises(ApiError) as error:
        insertion_options(normalize(body), draft, DispatchLocks(**locks), 'A', 'V10', road)
    assert error.value.code == 'DISPATCH_LOCK_CONFLICT' and road.misses == 0


def test_preview_changes_both_affected_lines_reuses_third_and_no_longer_counts_deleted_car(settings):
    body = _fixture(3)
    settings.planning_road_source = 'TEST_GRID'
    body['vehicles'][1]['max_pieces'] = 20
    body['tasks'][2]['quote_id'] = 'KM2'
    data = normalize(body)
    original = recalculate(body, _draft({'V10': 'AB', 'V11': 'C', 'V12': 'D'}), SyntheticRoad(data))
    draft = _draft({'V10': 'B', 'V11': 'CA', 'V12': 'D'})
    road = SyntheticRoad(data)
    def reusable(r):
        return _reusable(r, data, road, settings)
    preview = preview_dispatch(data, draft, original, road, reusable)
    assert preview['changed_vehicle_ids'] == ['V10', 'V11']
    assert road.reads == 3 and preview['result']['algorithm']['reused_vehicle_ids'] == ['V12']
    assert not preview['result']['confirmable'] and preview['result']['execution_scope'] == 'PREVIEW_ONLY'
    assert preview['result']['routes'] == recalculate(body, draft, SyntheticRoad(data))['routes']
    draft = _draft({'V11': 'CA', 'V12': 'D'}, 'B')
    second = preview_dispatch(data, draft, preview['result'], road, reusable)
    assert second['changed_vehicle_ids'] == ['V10'] and second['result']['check']['common_fee'] == '36.00'
    vehicle = data['vehicles']['V12']
    vehicle['plate'] = 'changed'
    assert not reusable(original['routes'][2])


@pytest.mark.parametrize('locks', [{'vehicle': ['C']}, {'order': ['C']}, {'routes': ['V11']}, {'mode': ['D']}])
def test_lock_references_are_validated_against_the_submitted_draft(locks):
    with pytest.raises(ApiError) as error:
        validate_dispatch(_fixture(), _draft({'V10': 'AB'}, 'C', 'D'), locks)
    assert error.value.code == 'DISPATCH_LOCK_CONFLICT'


def test_preserve_relative_order_and_mode_but_fill_another_car():
    body = _fixture(3)
    for store in body['tasks'][2:]:
        store['common_unit_price'] = '10.00'
    draft = _draft({'V10': 'BA'}, 'C', 'D')
    locks = {'order': ['A', 'B'], 'vehicle': ['A'], 'mode': ['C']}
    result = allocate_dispatch(body, draft, FixtureRoad(body), optimize_remaining=True, locks=locks)
    lines = {r['vehicle_id']: r['task_ids'] for r in result['routes']}
    assert lines == {'V10': ['B', 'A'], 'V11': ['D']}
    assert [r['task_id'] for r in result['common']] == ['C']
    assert result['algorithm']['candidate_count'] and result['check']['valid']
    locks.pop('order')
    result = allocate_dispatch(body, draft, FixtureRoad(body), optimize_remaining=True, locks=locks)
    assert result['routes'][0]['task_ids'] == ['A', 'B']


def test_automatic_dedicated_never_enters_sealed_line_or_changes_mode():
    body = _fixture(2)
    draft = _draft({'V10': 'B'}, 'CD', automatic='A')
    locks = {'routes': ['V10'], 'mode': ['A']}
    result = allocate_dispatch(body, draft, FixtureRoad(body), locks=locks)
    assert [r['task_ids'] for r in result['routes']] == [['B'], ['A']]
    body['vehicles'].pop()
    with pytest.raises(ApiError) as error:
        allocate_dispatch(body, draft, FixtureRoad(body), locks=locks)
    assert error.value.code == 'DISPATCH_LOCK_CONFLICT'


def test_partial_search_respects_cancellation():
    body = _fixture()
    def stop():
        raise StopSearch('CANCELLED')
    with pytest.raises(StopSearch) as error:
        allocate_dispatch(body, _draft({}, 'ABCD'), FixtureRoad(body), stop, optimize_remaining=True)
    assert error.value.reason == 'CANCELLED'


def _run(client, runner, snapshot, **kwargs):
    job = new_job(client, snapshot, kind='MANUAL', **kwargs)
    runner.run(runner.claim())
    done = client.get('/api/planning/jobs/' + job['id']).json()
    assert done['status'] == 'COMPLETED', done
    return plan(client, done['plan_id'])


def _counts(app):
    with app.state.sessions() as db:
        return tuple(db.scalar(select(func.count()).select_from(model)) for model in (PlanVersion, PlanningJob))


def test_preview_and_recommendation_do_not_write_then_worker_publishes_locked_draft(basis, app, runner):
    client, _, _, first, second, vehicle = basis
    snapshot = frozen(basis)
    a, b, car = first['id'], second['id'], vehicle['id']
    draft = _draft({car: [a]}, [b])
    saved = _run(client, runner, snapshot, draft=draft)
    url = f"/api/planning/plans/{saved['id']}/"
    payload = {'draft': draft, 'road_provider': 'AMAP'}
    result = client.post(url + 'preview', json=payload)
    assert result.status_code == 200, result.text
    trial = result.json()
    assert trial['changed_vehicle_ids'] == [] and trial['result']['algorithm']['road_stats']['fixture_reads'] == 0
    assert trial['result']['algorithm']['route_mode'] == 'TRUCK' and not trial['result']['confirmable']
    assert client.post(url + 'preview', json={**payload, 'route_mode': 'DRIVING'}).status_code == 422
    assert client.post(url + 'preview', json={**payload, 'road_provider': 'BAIDU'}).status_code == 409
    assert client.post(url + 'preview', json={**payload, 'draft': _draft({car: [a, a]})}).status_code == 422
    response = client.post(url + 'insertions', json={**payload, 'task_id': b, 'vehicle_id': car})
    assert response.status_code == 200, response.text
    assert len(response.json()['items']) == 2
    assert _counts(app) == (1, 1)
    assert plan(client, saved['id'])['content_hash'] == saved['content_hash']
    after = _run(client, runner, snapshot, parent_id=saved['id'], expected=saved['version'],
                 draft=draft, locks={'routes': [car]}, optimize_remaining=True)
    assert after['result']['routes'][0]['task_ids'] == [a]
    assert after['result']['algorithm']['locks']['routes'] == [car]
    assert _counts(app) == (2, 2)


@pytest.mark.parametrize('mode', ['DRIVING', 'TRUCK'])
def test_provider_rejection_is_fatal_for_both_preview_actions(basis, app, runner, monkeypatch, mode):
    client, warehouse, _, first, second, vehicle = basis
    for i, entity in enumerate((warehouse, first, second)):
        kind = 'stores' if i else 'warehouses'
        update = client.patch(f"/api/{kind}/{entity['id']}", json={
            'expected_revision': entity['revision'], 'crs': 'GCJ02', 'longitude': f'121.4{i}', 'latitude': '31.2'})
        assert update.status_code == 200
    settings = runner.settings
    settings.planning_route_mode = mode
    a, b, car = first['id'], second['id'], vehicle['id']
    saved = _run(client, runner, frozen(basis), draft=_draft({}, [a, b]))
    settings.planning_road_source = 'LIVE'
    settings.planning_route_mode = 'DRIVING' if mode == 'TRUCK' else 'TRUCK'
    settings.truck_live_calls_enabled = settings.driving_live_calls_enabled = True
    settings.amap_web_service_key = SecretStr('TEST_KEY_MUST_NOT_LEAK')
    url = f"/api/planning/plans/{saved['id']}/"
    calls = []

    def denied(request):
        calls.append(str(request.url).split('?')[0])
        return httpx.Response(200, json={'status': '0', 'infocode': '10001', 'info': 'TEST_KEY_MUST_NOT_LEAK'})

    original = TruckRoad.__init__

    def init(self, *args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(denied)
        original(self, *args, **kwargs)

    monkeypatch.setattr(TruckRoad, '__init__', init)
    for action, payload in (('preview', {'draft': _draft({car: [a]}, [b])}),
                            ('insertions', {'draft': _draft({}, [a, b]), 'vehicle_id': car, 'task_id': a})):
        reply = client.post(url + action, json=payload)
        assert reply.status_code == 502, reply.text
        assert 'TEST_KEY_MUST_NOT_LEAK' not in reply.text and 'API接口' in reply.text
    endpoint = (DRIVING if mode == 'DRIVING' else TRUCK)['AMAP'][0]
    assert calls == [endpoint, endpoint]
    assert _counts(app) == (1, 1)


@pytest.mark.parametrize('mode', ['DRIVING', 'TRUCK'])
def test_fresh_provider_receipts_reused_only_with_unchanged_binding(basis, app, runner, monkeypatch, mode):
    from test_plan_modes import live
    client, _, _, first, second, vehicle = basis
    calls = []
    live(runner, monkeypatch, calls)
    runner.settings.planning_route_mode = mode
    a, b, car = first['id'], second['id'], vehicle['id']
    draft = _draft({car: [a, b]})
    saved = _run(client, runner, frozen(basis), draft=draft)
    endpoint = (DRIVING if mode == 'DRIVING' else TRUCK)['AMAP'][0]
    assert calls == [endpoint, endpoint]
    calls.clear()
    runner.settings.planning_route_mode = 'TRUCK' if mode == 'DRIVING' else 'DRIVING'
    url = f"/api/planning/plans/{saved['id']}/preview"
    unchanged = client.post(url, json={'draft': draft})
    assert unchanged.status_code == 200, unchanged.text
    assert not calls and unchanged.json()['changed_vehicle_ids'] == []
    changed = client.post(url, json={'draft': _draft({car: [b, a]})})
    assert changed.status_code == 200, changed.text
    assert changed.json()['changed_vehicle_ids'] == [car] and calls == [endpoint, endpoint]
    assert _counts(app) == (1, 1)


@pytest.mark.parametrize('automatic', [True, False])
def test_optimization_frees_capacity_for_mandatory_delivery_even_if_other_order_costs_more(automatic):
    body = _fixture()
    # A is cheap on the existing route. B must be inserted and A must move
    # to common, even though pricing A alone would never suggest that move.
    body['vehicles'][0]['max_pieces'] = 6
    body['tasks'][1]['delivery_mode'] = 'DEDICATED_ONLY'
    draft = _draft({'V10': 'A'}, 'CD', pending='' if automatic else 'B', automatic='B' if automatic else '')
    result = allocate_dispatch(body, draft, FixtureRoad(body), optimize_remaining=True,
                               locks={'mode': ['B'] if automatic else ['C']})
    assert result['routes'][0]['task_ids'] == ['B'] and result['check']['valid']
    assert [x['task_id'] for x in result['common']] == ['A', 'C', 'D']
    # A hard vehicle lock takes precedence over an otherwise valid repair.
    blocked = allocate_dispatch(body, draft, FixtureRoad(body), optimize_remaining=True, locks={'vehicle': ['A']})
    assert blocked['routes'][0]['task_ids'] == ['A'] and blocked['unassigned'][0]['task_id'] == 'B'


def test_shared_pair_can_use_spare_vehicle_while_locked_line_stays_in_exact_order():
    body = _fixture(2)
    draft = _draft({'V10': 'BA'}, 'CD')
    result = allocate_dispatch(body, draft, FixtureRoad(body), optimize_remaining=True, locks={'routes': ['V10']})
    assert [r['task_ids'] for r in result['routes']] == [['B', 'A'], ['C', 'D']]
    assert result['total_fee'] == '45.00' and result['check']['valid']


def test_order_anchors_permit_insertions_between_them():
    body = _fixture()
    body['vehicles'][0]['max_pieces'] = 16
    body['tasks'][2]['quote_id'] = 'KM2'
    body['tasks'][2]['latest_arrival_at'] = '2026-11-11T12:00:00+08:00'
    body['roads']['directed_duration_seconds'][3][1] = 1
    body['roads']['directed_distance_m'][3][1] = 1
    body['roads']['directed_duration_seconds'][1][2] = 1
    body['roads']['directed_distance_m'][1][2] = 1
    draft = _draft({'V10': 'CB'}, 'D', automatic='A')
    result = allocate_dispatch(body, draft, FixtureRoad(body), optimize_routes=True, locks={'order': ['B', 'C']})
    assert result['routes'][0]['task_ids'] == ['C', 'A', 'B']
