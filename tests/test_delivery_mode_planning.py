"""Exercise delivery policy through frozen orders, both solvers and final billing."""
from copy import deepcopy
from io import BytesIO
import json

from openpyxl import load_workbook
import pytest

from app.api import ApiError
from app.models import InputSnapshot
from app.planning_inputs import content_hash, encode
from app.route_deep import optimize_deep
from app.route_verification import complete
from app.routing_engine import assemble, check_result, evaluate_route, normalize
from test_plan_api import frozen, new_job, plan, waited
from test_route_neighborhood import problem
from test_stage4 import DAY, basis, commit, day_state, detail, previewed


def set_mode(client, store, mode, **values):
    response = client.patch('/api/stores/' + store['id'], json={
        'expected_revision': store['revision'], 'delivery_mode': mode, **values})
    assert response.status_code == 200, response.text
    return response.json()


def test_mixed_mode_cost_and_independent_verification():
    body, road = problem(n=4, cars=1, capacity=4)
    # Dedicated is mandatory for 0 even though common is free. Store 1 must
    # remain common even though adding it to this car would cost just 2.
    body['tasks'][0].update(delivery_mode='DEDICATED_ONLY', common_unit_price='0')
    body['tasks'][1].update(delivery_mode='COMMON_ONLY')
    body['tasks'][2].update(delivery_mode='AUTO')
    body['tasks'][3].update(common_unit_price='1')
    original = deepcopy(body)
    result = optimize_deep(body, road, budget_seconds=2)
    assert body == original
    data = normalize(body)
    assert complete(data, result)
    assert len(result['routes']) == 1 and set(result['routes'][0]['task_ids']) == {'0', '2'}
    assert {t['task_id'] for t in result['common']} == {'1', '3'}
    assert result['total_fee'] == '113.00'  # 10 + 2 + 100 + 1
    # An otherwise internally consistent older solution cannot bypass policy.
    for task in original['tasks']:
        task.pop('delivery_mode', None)
    old = normalize(original)
    bad = assemble(old, [evaluate_route(old, 'V0', ['1', '2'], road)], ['0', '3'], [])
    assert complete(old, bad) and not complete(data, bad)
    issues = check_result(data, bad)['issues']
    assert {e['task_id'] for e in issues if e['code'] == 'DELIVERY_MODE_CONFLICT'} == {'0', '1'}
    reads = road.reads
    assert evaluate_route(data, 'V0', ['1'], road)['errors'][0]['code'] == 'DELIVERY_MODE_CONFLICT'
    assert road.reads == reads


def test_dedicated_only_never_falls_back_when_fleet_unavailable():
    body, road = problem(n=1, cars=0)
    body['tasks'][0].update(delivery_mode='DEDICATED_ONLY', common_unit_price='0')
    with pytest.raises(ApiError) as ex:
        optimize_deep(body, road, budget_seconds=1)
    assert ex.value.code == 'DEEP_NO_FEASIBLE_PLAN'


def test_day_snapshot_manual_job_automatic_job_and_export(basis, app):
    c, _, _, a, b, vehicle = basis
    app.state.settings.planning_road_source = 'TEST_GRID'
    set_mode(c, a, 'DEDICATED_ONLY', common_unit_price=None)
    set_mode(c, b, 'COMMON_ONLY', dedicated_quote_id=None, common_unit_price='0')
    preview = previewed(c, [[a['name'], 3, a['code']], [b['name'], 4, b['code']]])
    snapshot = commit(c, preview).json()['snapshot_id']
    body = detail(c, snapshot)['input']
    for rows in (preview['result']['items'], day_state(c)['items'], body['tasks']):
        assert [t['delivery_mode'] for t in rows] == ['DEDICATED_ONLY', 'COMMON_ONLY']
        assert not any(t['configuration_warnings'] for t in rows)
    draft = dict(routes=[dict(vehicle_id=vehicle['id'], task_ids=[a['id']])],
                 common_ids=[b['id']], unassigned_ids=[])
    for forbidden in [dict(routes=[], common_ids=[a['id'], b['id']]),
                      dict(routes=[dict(vehicle_id=vehicle['id'], task_ids=[a['id'], b['id']])], common_ids=[]),
                      dict(auto_dedicated_ids=[b['id']], common_ids=[])]:
        error = c.post('/api/planning/jobs', json=dict(snapshot_id=snapshot, expected_head=0, kind='MANUAL',
                                                        draft={**draft, **forbidden}))
        assert error.status_code == 422 and error.json()['code'] == 'DELIVERY_MODE_CONFLICT'
    for version, options in enumerate([{}, dict(kind='MANUAL', draft=draft)]):
        job = waited(c, new_job(c, snapshot, expected=version, **options))
        assert job['status'] == 'COMPLETED', job
        result = plan(c, job['plan_id'])['result']
        assert result['check']['valid']
        assert result['routes'][0]['task_ids'] == [a['id']]
        assert result['common'][0]['task_id'] == b['id']
        assert result['common'][0]['fee'] == '0.00' and result['common'][0]['reason'] == '门店指定共配'
        export = c.get('/api/planning/plans/' + job['plan_id'] + '/export.xlsx')
        wb = load_workbook(BytesIO(export.content))
        headers, *rows = wb['逐店分配'].values
        assert headers[-1] == '门店配送方式'
        assert [(row[4], row[-1]) for row in rows] == [('专车', '专车配送'), ('共配', '共配')]
        wb.close()


@pytest.mark.parametrize('mode,missing', [('DEDICATED_ONLY', 'dedicated_quote_id'), ('COMMON_ONLY', 'common_unit_price')])
def test_missing_required_price_rejected_before_queueing(basis, mode, missing):
    c, _, _, store, *_ = basis
    set_mode(c, store, mode, **{missing: None})
    snap = frozen(basis)
    response = c.post('/api/planning/jobs', json={'snapshot_id': snap, 'expected_head': 0})
    assert response.status_code == 422 and response.json()['code'] == 'DELIVERY_PRICE_MISSING'
    assert store['code'] in response.json()['message']


def test_legacy_snapshot_preserved_until_store_policy_changes(basis, app):
    c, _, _, store, *_ = basis
    snap = frozen(basis)
    with app.state.sessions() as db:
        row = db.get(InputSnapshot, snap)
        legacy = json.loads(row.content)
        for item in legacy['tasks'] + legacy['stores']:
            assert item.pop('delivery_mode') == 'AUTO'
        row.content = encode(legacy)
        row.content_hash = content_hash(legacy)
        db.commit()
    assert not day_state(c)['latest_snapshot']['input_changed']
    assert normalize(detail(c, snap)['input'])['tasks'][store['id']]['delivery_mode'] == 'AUTO'
    set_mode(c, store, 'DEDICATED_ONLY')
    state = day_state(c)
    assert state['latest_snapshot']['input_changed']
    assert c.post('/api/planning/jobs', json={'snapshot_id': snap, 'expected_head': 0}).status_code == 409
    response = c.post('/api/planning/days/' + DAY + '/snapshots', json={
        'expected_revision': state['revision'], 'expected_fingerprint': state['input_fingerprint']})
    fresh = detail(c, response.json()['id'])['input']
    assert fresh['tasks'][0]['delivery_mode'] == 'DEDICATED_ONLY'
    assert fresh['tasks'][0]['common_unit_price'] == '2.25'
    assert normalize(fresh)['tasks'][store['id']]['common_unit_price'] is None
    assert detail(c, snap)['input'] == legacy


def test_delivery_mode_change_blocks_stale_manual_drafts_before_and_during_job(basis, monkeypatch):
    from app import plan_service

    c, _, _, a, b, _ = basis
    snap = frozen(basis)
    draft = dict(routes=[], common_ids=[a['id'], b['id']], unassigned_ids=[])
    original = plan_service.allocate_dedicated

    def change_policy(*args, **kwargs):
        result = original(*args, **kwargs)
        set_mode(c, a, 'DEDICATED_ONLY')
        return result

    monkeypatch.setattr(plan_service, 'allocate_dedicated', change_policy)
    job = waited(c, new_job(c, snap, kind='MANUAL', draft=draft))
    assert job['status'] == 'FAILED' and job['error_code'] == 'INPUT_CHANGED'
    assert not job['plan_id']
    response = c.post('/api/planning/jobs', json=dict(snapshot_id=snap, expected_head=0, kind='MANUAL', draft=draft))
    assert response.status_code == 409 and response.json()['code'] == 'INPUT_CHANGED'
    assert '配送方式' in response.json()['message']


def test_all_common_by_policy_skips_roads_and_can_be_confirmed(basis):
    c, _, _, a, b, _ = basis
    for store in (a, b):
        set_mode(c, store, 'COMMON_ONLY', common_unit_price='250')
    snap = frozen(basis)
    job = waited(c, new_job(c, snap))
    result = plan(c, job['plan_id'])['result']
    assert not result['routes'] and result['total_fee'] == '1750.00'
    assert result['check']['valid'] and result['algorithm']['road_stats']['calls'] == 0
    assert c.post('/api/planning/plans/' + job['plan_id'] + '/confirm', json={'expected_head': 1}).status_code == 201
