"""Exercise route selection and inheritance against a private DB and fake providers."""
from io import BytesIO
import json

import httpx
from openpyxl import load_workbook
import pytest
from pydantic import SecretStr

from app.models import InputSnapshot, PlanningExecution
from app.plan_service import append_version
from app.road_service import TruckRoad
from app.vendor_roads import TRUCK, DRIVING
from test_driving_reference import response
from test_plan_api import DAY, frozen, new_job, plan
from test_planning_queue_deadline import common_result
from test_planning_worker_lifecycle import runner
from test_stage4 import basis


def live(runner, monkeypatch, calls, *, fail_after=None):
    s = runner.settings
    s.planning_road_source = 'LIVE'
    s.truck_live_calls_enabled = s.driving_live_calls_enabled = True
    s.amap_web_service_key = SecretStr('FAKE_PRIVATE_KEY')
    original = TruckRoad.__init__

    def send(request):
        endpoint = str(request.url).split('?')[0]
        calls.append(endpoint)
        if fail_after is not None and len(calls) > fail_after:
            return httpx.Response(200, json={'errcode': 10001, 'infocode': 10001, 'info': 'FAKE_PRIVATE_KEY'})
        if endpoint == TRUCK['AMAP'][0]:
            result = {'errcode': '0', 'data': {'route': {'paths': [
                {'distance': '1000', 'duration': '60', 'restriction': '-1'}]}}}
        else:
            assert endpoint == DRIVING['AMAP'][0]
            result = response()
        return httpx.Response(200, json=result)

    def init(self, *args, **kwargs):
        original(self, *args, transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(TruckRoad, '__init__', init)


def run(client, runner, job, *, success=True):
    runner.run(runner.claim())
    done = client.get('/api/planning/jobs/' + job['id']).json()
    if success:
        assert done['status'] == 'COMPLETED', done
        return plan(client, done['plan_id'])
    return done


def manual(basis, parent):
    _, _, _, a, b, v = basis
    return dict(kind='MANUAL', parent_id=parent['id'], draft=dict(
        routes=[dict(vehicle_id=v['id'], task_ids=[a['id'], b['id']])], common_ids=[], unassigned_ids=[]))


def test_batch_choice_survives_queue_and_history_branches(basis, runner, monkeypatch):
    client = basis[0]
    calls = []
    live(runner, monkeypatch, calls)
    snapshot = frozen(basis)
    runner.settings.planning_route_mode = 'DRIVING'
    truck_job = new_job(client, snapshot, route_mode='TRUCK', budget_seconds=2)
    assert truck_job['route_mode'] == 'TRUCK'
    with runner.sessions() as db:
        assert json.loads(db.get(PlanningExecution, truck_job['id']).identity_json)['mode'] == 'TRUCK'
    truck = run(client, runner, truck_job)
    assert set(calls) == {TRUCK['AMAP'][0]}
    assert truck['route_mode'] == 'TRUCK' and truck['root_version'] == 1
    assert truck['verification_status'] == 'UNVERIFIED' and truck['result']['routes']
    assert not truck['confirmable'] and truck['result']['execution_scope'] == 'REFERENCE_ONLY'
    assert client.post('/api/planning/plans/' + truck['id'] + '/confirm', json={'expected_head':1}).status_code == 422
    calls.clear()
    car_job = new_job(client, snapshot, 1, route_mode='DRIVING', budget_seconds=2)
    runner.settings.planning_route_mode = 'TRUCK'
    car = run(client, runner, car_job)
    assert set(calls) == {DRIVING['AMAP'][0]} and car['root_version'] == 2
    assert car['route_mode'] == 'DRIVING' and car['verification_status'] == 'REFERENCE'
    override = client.post('/api/planning/jobs', json=dict(
        snapshot_id=snapshot, expected_head=2, route_mode='DRIVING', **manual(basis, truck)))
    assert override.status_code == 422 and override.json()['code'] == 'ROUTE_MODE_INHERITED'
    calls.clear()
    runner.settings.planning_route_mode = 'DRIVING'
    third = run(client, runner, new_job(client, snapshot, 2, **manual(basis, truck)))
    fourth = run(client, runner, new_job(client, snapshot, 3, **manual(basis, third)))
    assert set(calls) == {TRUCK['AMAP'][0]} and fourth['root_version'] == 1 and fourth['parent_id'] == third['id']
    restored = client.post('/api/planning/plans/' + car['id'] + '/restore', json={'expected_head': 4}).json()
    assert restored['route_mode'] == 'DRIVING' and restored['root_version'] == 2
    rows = client.get(f'/api/planning/days/{DAY}/plans').json()['items']
    assert [(r['route_mode'], r['root_version']) for r in rows] == [
        ('DRIVING',2), ('TRUCK',1), ('TRUCK',1), ('DRIVING',2), ('TRUCK',1)]
    book = load_workbook(BytesIO(client.get('/api/planning/plans/' + fourth['id'] + '/export.xlsx').content))
    values = dict(book['版本与汇总'].values)
    assert values['路径规划方式'] == '货车' and values['来源总规划'] == 'V1' and '未核验' in values['道路核验状态']
    book.close()


@pytest.mark.parametrize('mode', ['TRUCK', 'DRIVING'])
def test_no_alternative_version_on_partial_service_failure(basis, runner, monkeypatch, mode):
    client = basis[0]
    calls = []
    live(runner, monkeypatch, calls, fail_after=1)
    snapshot = frozen(basis)
    job = new_job(client, snapshot, route_mode=mode, budget_seconds=2)
    done = run(client, runner, job, success=False)
    assert done['status'] == 'FAILED' and done['error_code'] == 'ROAD_API_ERROR', done
    assert all(text in done['error_message'] for text in ('高德', '货车' if mode == 'TRUCK' else '普通驾车', 'API接口'))
    assert 'FAKE_PRIVATE_KEY' not in json.dumps(done)
    assert not done['plan_id'] and not client.get(f'/api/planning/days/{DAY}/plans').json()['items']
    assert set(calls) == {(TRUCK if mode == 'TRUCK' else DRIVING)['AMAP'][0]}


def test_missing_service_and_unknown_legacy_mode_are_rejected(basis, runner):
    client = basis[0]
    s = runner.settings
    s.planning_road_source = 'LIVE'
    s.driving_live_calls_enabled = True
    s.truck_live_calls_enabled = False
    s.amap_web_service_key = None
    snapshot = frozen(basis)
    modes = client.get('/api/planning/capabilities').json()['route_modes']
    for mode, code in [('TRUCK', 'LIVE_CALLS_DISABLED'), ('DRIVING', 'LIVE_KEY_MISSING')]:
        assert not modes[mode]['available']
        reply = client.post('/api/planning/jobs', json=dict(snapshot_id=snapshot, expected_head=0, route_mode=mode))
        assert reply.status_code == 422 and reply.json()['code'] == code
    with runner.sessions() as db:
        row = db.get(InputSnapshot, snapshot)
        saved = append_version(db, row, common_result(json.loads(row.content)), row.created_by, row.created_by_name)
        saved_id = saved.id
        db.commit()
    old = plan(client, saved_id)
    assert old['route_mode'] is None
    reply = client.post('/api/planning/jobs', json=dict(snapshot_id=snapshot, expected_head=1, **manual(basis, old)))
    assert reply.status_code == 422 and reply.json()['code'] == 'ROUTE_MODE_UNKNOWN'


def test_recovered_common_only_plan_keeps_truck_mode_and_rejects_failed_manual(basis, runner, monkeypatch):
    from test_planning_execution import _expire
    client, _, _, first, second, _ = basis
    calls = []
    live(runner, monkeypatch, calls)
    for store in (first, second):
        reply = client.patch('/api/stores/' + store['id'], json=dict(
            expected_revision=store['revision'], common_unit_price='0'))
        assert reply.status_code == 200
    snapshot = frozen(basis)
    job = new_job(client, snapshot, route_mode='TRUCK', budget_seconds=3)
    runner.claim()
    _expire(runner, job['id'])
    runner.settings.planning_route_mode = 'DRIVING'
    saved = run(client, runner, job)
    assert saved['route_mode'] == 'TRUCK' and saved['root_version'] == 1
    assert saved['verification_status'] == 'COMMON_ONLY' and not saved['result']['routes']
    assert saved['confirmable']
    confirmed = client.post('/api/planning/plans/' + saved['id'] + '/confirm', json={'expected_head': 1}).json()
    assert confirmed['root_version'] == 1 and confirmed['route_mode'] == 'TRUCK'
    calls.clear()

    def timeout(self, *args, **kwargs):
        calls.append(self.settings.planning_route_mode)
        raise httpx.ReadTimeout('FAKE_PRIVATE_KEY')

    monkeypatch.setattr(TruckRoad, '_provider_get', timeout)
    job = new_job(client, snapshot, 2, **manual(basis, confirmed))
    done = run(client, runner, job, success=False)
    assert calls == ['TRUCK', 'TRUCK'] and done['error_code'] == 'ROAD_TIMEOUT'
    assert done['status'] == 'FAILED' and not done['plan_id'] and 'FAKE_PRIVATE_KEY' not in done['error_message']
    assert client.get(f'/api/planning/days/{DAY}/plans').json()['head_version'] == 2
    assert plan(client, saved['id'])['content_hash'] == saved['content_hash']


@pytest.mark.parametrize('vendor', ['BAIDU', 'TENCENT'])
@pytest.mark.parametrize('mode', ['TRUCK', 'DRIVING'])
def test_explicit_route_uses_selected_vendor_for_total_plan(basis, runner, monkeypatch, vendor, mode):
    from test_map_profile_runtime import add
    client = basis[0]
    calls = []
    runner.settings.planning_road_source = 'LIVE'
    runner.settings.planning_route_mode = 'DRIVING' if mode == 'TRUCK' else 'TRUCK'
    runner.settings.truck_live_calls_enabled = runner.settings.driving_live_calls_enabled = True
    original = TruckRoad.__init__

    def send(request):
        calls.append(str(request.url).split('?')[0])
        item = {'duration': 1, 'distance': 1000, 'restriction': {'status': 0},
                'polyline': [31.20, 121.40, 0, 10000], 'steps': [{'path': '121.4,31.2;121.41,31.2'}]}
        return httpx.Response(200, json={'status': 0, 'result': {'restriction': {'type': 0}, 'routes': [item]}})

    def init(self, *args, **kwargs):
        original(self, *args, transport=httpx.MockTransport(send), **kwargs)

    monkeypatch.setattr(TruckRoad, '__init__', init)
    add(client, 0, 'A', vendor)
    job = new_job(client, frozen(basis), route_mode=mode, road_provider=vendor, budget_seconds=2)
    saved = run(client, runner, job)
    assert set(calls) == {(TRUCK if mode == 'TRUCK' else DRIVING)[vendor][0]}
    assert saved['route_mode'] == mode and saved['road_provider'] == vendor
    assert saved['result']['routes'] and not saved['confirmable']
    assert 'MOCK_WEB' not in json.dumps(saved)


def test_pre_upgrade_default_kept_without_explicit_mode_and_provider_change_is_fenced(basis, runner, monkeypatch):
    from test_map_profile_runtime import add
    from test_planning_execution import _expire
    client = basis[0]
    snapshot = frozen(basis)
    runner.settings.planning_route_mode = 'DRIVING'
    legacy = new_job(client, snapshot, budget_seconds=2)
    runner.settings.planning_route_mode = 'TRUCK'
    saved = run(client, runner, legacy)
    assert saved['route_mode'] == 'DRIVING' and saved['root_version'] == 1
    calls = []
    live(runner, monkeypatch, calls)
    add(client, 0, 'A', 'BAIDU')
    switching = new_job(client, snapshot, 1, route_mode='TRUCK', road_provider='BAIDU')
    runner.claim()
    _expire(runner, switching['id'])
    add(client, 1, 'B', 'TENCENT')
    done = run(client, runner, switching, success=False)
    assert done['status'] == 'FAILED' and done['error_code'] == 'ROAD_POLICY_CHANGED'
    assert not calls and not done['plan_id']
    assert client.get(f'/api/planning/days/{DAY}/plans').json()['head_version'] == 1


def test_history_provenance_is_scoped_to_page_and_never_reads_unrelated_bodies(basis, runner, monkeypatch):
    from app import plan_modes, plan_queries
    from test_group_read_queries import statements
    from test_plan_queries import seed_versions
    ids = seed_versions(basis[0].app, frozen(basis), 20)
    reads = []
    decode = plan_modes._record

    def count(raw, key):
        reads.append(key)
        return decode(raw, key)

    monkeypatch.setattr(plan_modes, '_record', count)
    with runner.sessions() as db, statements(db) as queries:
        page = plan_queries.version_page(db, DAY, None, 2, 3)
    assert [i['id'] for i in page['items']] == ids[::-1][2:5]
    assert all(i['route_mode'] is None for i in page['items'])
    assert reads.count('mode') == 3
    assert not any('plan_versions.content ' in sql or 'planning_jobs.request ' in sql for sql in queries)


def test_successful_empty_paths_do_not_masquerade_as_a_provider_outage(basis, runner, monkeypatch):
    client = basis[0]
    calls = []
    live(runner, monkeypatch, calls)
    monkeypatch.setattr('test_plan_modes.response', lambda: {
        'status': '1', 'infocode': '10000', 'route': {'paths': []}, 'count': '0'})
    job = new_job(client, frozen(basis), route_mode='DRIVING', budget_seconds=2)
    item = run(client, runner, job)
    assert calls and item['route_mode'] == 'DRIVING'
    assert item['road_source'] == 'COMMON_ONLY' and len(item['result']['common']) == 2
    assert item['result']['algorithm']['road_stats']['no_path_count'] > 0
