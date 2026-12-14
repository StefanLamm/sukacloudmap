"""Exercise runtime profile changes with synthetic credentials and no real requests."""
import json
import logging

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy import select

from app import regions
from app.amap_limits import AMapRateLimiter, RateLimitWaitError
from app.api import ApiError
from app.map_service import MapSearchService
from app.models import LocationTask, PlanningExecution, PlanningJob
from app.plan_service import _verify_current_job_roads, verify_deep_result
from app.planning_content import content_hash
from app.road_service import DrivingRoad, TruckRoad
from app.vendor_roads import DRIVING, TRUCK
from conftest import USER_PASSWORD, create_member, login
from test_amap_update import geocode
from test_deep_publication_guard import fresh_case, reseal
from test_driving_reference import response as driving_response
from test_master_actions import imported_warehouses
from test_plan_api import frozen, new_job, plan
from test_planning_worker_lifecycle import runner
from test_stage4 import basis


def add(client, revision, name, provider='AMAP', *, apply=True, web=True):
    payload = dict(expected_revision=revision, name=name, provider=provider, apply=apply)
    if provider != 'OPEN':
        payload['js_key'] = 'MOCK_PUBLIC_' + name
        if web:
            payload['web_key'] = 'MOCK_WEB_' + name
    if provider == 'AMAP':
        payload['security_code'] = 'MOCK_SECURITY_' + name
    result = client.post('/api/maps/profiles', json=payload)
    assert result.status_code in {200, 201}, result.text
    return result.json()


def apply_profile(client, revision, profile_id):
    result = client.post(f'/api/maps/profiles/{profile_id}/apply', json={'expected_revision': revision})
    assert result.status_code == 200, result.text
    return result.json()


def test_admin_route_and_active_provider_policy(client):
    page = client.get('/api-keys', follow_redirects=False)
    assert page.status_code == 303 and page.headers['location'] == '/login'
    login(client)
    assert client.get('/api-keys').status_code == 200
    add(client, 0, 'A')
    policy = client.get('/api-keys').headers['content-security-policy']
    assert "script-src 'self';" in policy and '.amap.com' not in policy
    create_member(client)
    login(client, 'member', USER_PASSWORD)
    page = client.get('/api-keys', follow_redirects=False)
    assert page.status_code == 303 and page.headers['location'] == '/'
    config = client.get('/api/maps/config')
    assert config.json()['js_key'] == 'MOCK_PUBLIC_A'
    assert 'MOCK_WEB' not in config.text and 'MOCK_SECURITY' not in config.text
    assert 'https://*.amap.com' in client.get('/stores').headers['content-security-policy']


@pytest.mark.parametrize('provider,crs,script', [
    ('BAIDU', 'BD09', 'https://api.map.baidu.com'),
    ('TENCENT', 'GCJ02', 'https://map.qq.com'),
])
def test_vendor_configuration_and_no_amap_fallback(client, app, provider, crs, script):
    login(client)
    app.state.settings.amap_web_service_key = SecretStr('DEFAULT_WEB')
    app.state.settings.amap_js_key = SecretStr('DEFAULT_BROWSER')
    app.state.settings.amap_security_js_code = SecretStr('DEFAULT_CODE')
    app.state.map_proxy_transport = httpx.MockTransport(lambda _: pytest.fail('AMap proxy must be disabled'))
    add(client, 0, 'A', provider, web=False)
    config = client.get('/api/maps/config')
    assert config.json()['provider'] == provider and config.json()['crs'] == crs
    assert config.json()['js_ready'] and not config.json()['geocoder_ready']
    assert config.json()['js_key'] == 'MOCK_PUBLIC_A' and 'DEFAULT_' not in config.text
    policy = client.get('/planning').headers['content-security-policy']
    assert script in policy and '.amap.com' not in policy and 'unsafe-eval' not in policy
    assert client.get('/_AMapService/v4/maps').status_code == 404
    cap = client.get('/api/planning/capabilities').json()
    assert cap['road_provider'] == provider and not cap['truck_key_configured']
    add(client, 1, 'B', provider)
    assert client.get('/api/planning/capabilities').json()['truck_key_configured']
    assert client.get('/api/maps/config').json()['geocoder_ready']
    apply_profile(client, 2, 'default')
    cap = client.get('/api/planning/capabilities').json()
    assert cap['road_provider'] == 'AMAP' and cap['truck_key_configured']
    assert 'tile.openstreetmap.org' in client.get('/planning').headers['content-security-policy']


def test_private_keys_echoed_by_upstream_are_not_returned_or_logged(client, app, caplog):
    login(client)
    add(client, 0, 'A')
    caplog.set_level(logging.INFO, logger='httpx')

    def echo(request):
        if request.url.path == '/v4/maps':
            return httpx.Response(200, json={'message': request.url.params['jscode']})
        return httpx.Response(200, json={'status': '1', 'geocodes': [geocode(address=request.url.params['key'])]})

    transport = httpx.MockTransport(echo)
    app.state.map_proxy_transport = transport
    app.state.map_search = MapSearchService(app.state.settings, transport=transport)
    for path in ('/api/maps/search?q=测试地址&provider=AMAP', '/_AMapService/v4/maps'):
        response = client.get(path)
        assert response.status_code == 502 and 'MOCK_' not in response.text
    assert 'MOCK_SECURITY_A' not in caplog.text and 'MOCK_WEB_A' not in caplog.text


def test_lookup_proxy_and_import_follow_applied_key_only(client, app, tmp_path, monkeypatch, caplog):
    login(client)
    caplog.set_level(logging.INFO, logger='httpx')
    calls = []

    def provider(request):
        params = request.url.params
        calls.append((request.url.path, params.get('key'), params.get('jscode')))
        if request.url.path == '/v4/maps':
            return httpx.Response(200, json={'ok': True})
        if request.url.path == '/v3/config/district':
            return httpx.Response(503)
        if request.url.host == 'photon.komoot.io':
            return httpx.Response(200, json={'features': []})
        assert request.url.path == '/v3/geocode/geo'
        return httpx.Response(200, json={'status': '1', 'geocodes': [geocode()]})

    transport = httpx.MockTransport(provider)
    app.state.map_proxy_transport = app.state.region_transport = transport
    service = MapSearchService(app.state.settings, transport=transport, sessions=app.state.sessions)
    app.state.map_search = app.state.location_runner.search = service
    monkeypatch.setattr(regions, 'CACHE', tmp_path / 'districts.json')
    monkeypatch.setattr(regions, '_memory', None)

    add(client, 0, 'A')
    search = '/api/maps/search?q=合肥市东流路100号&provider=AMAP'
    assert client.get(search).json()['items'][0]['crs'] == 'GCJ02'
    assert client.get('/_AMapService/v4/maps').status_code == 200
    saved = add(client, 1, 'B', apply=False)
    assert client.get(search).status_code == 200
    assert calls == [('/v3/geocode/geo', 'MOCK_WEB_A', None), ('/v4/maps', 'MOCK_PUBLIC_A', 'MOCK_SECURITY_A')]
    profile_id = next(item['id'] for item in saved['items'] if item['name'] == 'B')
    apply_profile(client, saved['revision'], profile_id)
    # A matching address in the old key's cache cannot mask a bad replacement.
    imported_warehouses(client, '合肥市东流路100号')
    assert app.state.location_runner.run_once()
    row = client.get('/api/master-data/management').json()['warehouses'][0]
    assert row['location_status'] == 'LINKED' and row['crs'] == 'GCJ02'
    assert client.get(search).status_code == 200
    assert client.get('/_AMapService/v4/maps').status_code == 200
    assert client.get('/api/master-data/regions').status_code == 502
    assert calls[2:] == [('/v3/geocode/geo', 'MOCK_WEB_B', None),
                         ('/v4/maps', 'MOCK_PUBLIC_B', 'MOCK_SECURITY_B'),
                         ('/v3/config/district', 'MOCK_WEB_B', None)]
    assert 'MOCK_WEB_' not in caplog.text and 'MOCK_SECURITY_' not in caplog.text
    apply_profile(client, 3, 'default')
    assert client.get(search).status_code == 409  # stale tab
    assert len(calls) == 5
    assert client.get('/api/maps/search?q=合肥市东流路100号&provider=OPEN').json()['items'] == []
    assert calls[-1][1:] == (None, None)


def test_worker_resolves_key_for_each_attempt_without_changing_inflight_calls(basis, runner, monkeypatch):
    client, warehouse, _, first, second, vehicle = basis
    settings = runner.settings
    settings.planning_road_source = 'LIVE'
    settings.planning_route_mode = 'DRIVING'
    settings.driving_live_calls_enabled = True
    settings.amap_web_service_key = None
    calls = []

    def provider(request):
        calls.append(request.url.params['key'])
        if len(calls) == 1:
            add(client, 1, 'B')
        return httpx.Response(200, json=driving_response())

    original = DrivingRoad.__init__

    def init(self, *args, **kwargs):
        original(self, *args, transport=httpx.MockTransport(provider), **kwargs)

    monkeypatch.setattr(DrivingRoad, '__init__', init)
    for i, entity in enumerate((warehouse, first, second)):
        kind = 'stores' if i else 'warehouses'
        updated = client.patch(f"/api/{kind}/{entity['id']}", json={
            'expected_revision': entity['revision'], 'crs': 'GCJ02', 'longitude': f'121.4{i}', 'latitude': '31.2'})
        assert updated.status_code == 200
    snapshot = frozen(basis)
    assert client.post('/api/planning/jobs', json={'snapshot_id': snapshot, 'expected_head': 0}).json()['code'] == 'LIVE_KEY_MISSING'
    add(client, 0, 'A')
    draft = {'routes': [{'vehicle_id': vehicle['id'], 'task_ids': [first['id'], second['id']]}],
             'common_ids': [], 'unassigned_ids': []}
    for index, options in enumerate([{'kind': 'MANUAL', 'draft': draft}, {'budget_seconds': 2}]):
        created = new_job(client, snapshot, expected=index, **options)
        runner.run(runner.claim())
        done = client.get('/api/planning/jobs/' + created['id']).json()
        assert done['status'] == 'COMPLETED', done
        latest = plan(client, done['plan_id'])
        assert latest['result']['algorithm']['road_provider'] == 'AMAP'
        assert 'MOCK_' not in json.dumps(latest)
        with runner.sessions() as db:
            assert 'MOCK_' not in db.get(PlanningJob, done['id']).request
            assert 'MOCK_' not in db.get(PlanningExecution, done['id']).identity_json
    assert calls[:2] == ['MOCK_WEB_A'] * 2
    assert set(calls[2:]) == {'MOCK_WEB_B'}
    assert settings.amap_web_service_key is None


@pytest.mark.parametrize('mode', ['DRIVING', 'TRUCK'])
def test_no_silent_provider_change_on_new_or_queued_jobs(basis, runner, monkeypatch, mode):
    client = basis[0]
    settings = runner.settings
    settings.planning_road_source = 'LIVE'
    settings.planning_route_mode = mode
    settings.truck_live_calls_enabled = settings.driving_live_calls_enabled = True
    settings.amap_web_service_key = SecretStr('DEFAULT_WEB')
    snapshot = frozen(basis)
    monkeypatch.setattr(TruckRoad, '_provider_get', lambda *a: pytest.fail('Unexpected road request'))
    add(client, 0, 'A', 'BAIDU')
    stale = client.post('/api/planning/jobs', json={'snapshot_id': snapshot, 'expected_head': 0, 'road_provider': 'AMAP'})
    assert stale.status_code == 409 and stale.json()['code'] == 'ROAD_POLICY_CHANGED'
    job = new_job(client, snapshot, road_provider='BAIDU')
    add(client, 1, 'B', 'TENCENT')
    runner.run(runner.claim())
    failed = client.get('/api/planning/jobs/' + job['id']).json()
    assert failed['status'] == 'FAILED' and failed['error_code'] == 'ROAD_POLICY_CHANGED'
    add(client, 2, 'C', 'TENCENT', web=False)
    missing = client.post('/api/planning/jobs', json={'snapshot_id': snapshot, 'expected_head': 0})
    assert missing.status_code == 422 and missing.json()['code'] == 'LIVE_KEY_MISSING'


@pytest.mark.parametrize('provider,site,crs,name', [
    ('BAIDU', 'api.map.baidu.com', 'BD09', '百度地图'),
    ('TENCENT', 'apis.map.qq.com', 'GCJ02', '腾讯地图'),
])
def test_background_location_uses_selected_vendor_and_saves_its_provenance(
        client, app, provider, site, crs, name, caplog):
    login(client)
    caplog.set_level(logging.INFO, logger='httpx')
    calls = []
    address = '苏州市工业园区星港街100号'

    def lookup(request):
        calls.append(request.url.host)
        baidu = provider == 'BAIDU'
        assert request.url.params['ak' if baidu else 'key'] == 'MOCK_WEB_A'
        item = {'name' if baidu else 'title': address,
                'location': {'lng': 120.68, 'lat': 31.3}, 'address': address}
        return httpx.Response(200, json={'status': 0, 'result' if baidu else 'data': [item]})

    app.state.location_runner.search = MapSearchService(
        app.state.settings, transport=httpx.MockTransport(lookup), sessions=app.state.sessions)
    imported_warehouses(client, address)
    add(client, 0, 'A', provider)
    assert app.state.location_runner.run_once()
    row = client.get('/api/master-data/management').json()['warehouses'][0]
    assert row['location_status'] == 'LINKED' and row['crs'] == crs and name in row['location_source']
    assert calls == [site] and 'MOCK_WEB_A' not in caplog.text


@pytest.mark.parametrize('local_wait', [True, False])
def test_import_retries_local_waits_without_stalling_on_vendor_429(client, app, monkeypatch, local_wait):
    login(client)
    add(client, 0, 'A', 'TENCENT')
    imported_warehouses(client, '合肥市测试地址', '淮安市测试地址')
    calls = []

    def throttle(request):
        calls.append(request.url.host)
        return httpx.Response(429)

    def pace(self, service):
        if local_wait:
            raise RateLimitWaitError('WAIT')

    monkeypatch.setattr(AMapRateLimiter, 'acquire', pace)
    app.state.location_runner.search = MapSearchService(
        app.state.settings, transport=httpx.MockTransport(throttle), sessions=app.state.sessions)
    assert app.state.location_runner.run_once()
    assert calls == ([] if local_wait else ['apis.map.qq.com'])
    with app.state.sessions() as db:
        statuses = sorted(db.scalars(select(LocationTask.status)))
    assert statuses == (['QUEUED', 'QUEUED'] if local_wait else ['MANUAL', 'QUEUED'])


@pytest.mark.parametrize('field,altered', [('endpoint', DRIVING['TENCENT'][0]), ('strategy', 0)])
def test_resealed_foreign_source_receipt_cannot_pass_final_validation(fresh_case, field, altered):
    body, road, result = fresh_case
    segment = result['routes'][0]['segments'][0]
    receipt = segment['actual_source_receipt']
    receipt['request'][field] = altered
    digest = content_hash({k: v for k, v in {**receipt, 'polyline': segment['polyline']}.items() if k != 'evidence_hash'})
    receipt['evidence_hash'] = segment['provider_evidence_hash'] = digest
    result['algorithm']['final_validation']['selected_provider_sources'][segment['provider_cache_key']]['evidence_hash'] = digest
    reseal(body, result)
    with pytest.raises(ApiError) as exc:
        verify_deep_result(body, result, road)
    assert exc.value.code == 'DEEP_ROAD_RECEIPT'


@pytest.mark.parametrize('foreign_on', ['outer', 'measured'])
def test_manual_receipt_rejects_wrong_provider_even_with_identical_geometry(fresh_case, monkeypatch, foreign_on):
    _, road, result = fresh_case
    segments = result['routes'][0]['segments']
    indexed = {}
    for segment in segments:
        request = segment['request']
        key = content_hash(road.provider_request(request['origin'], request['destination']))
        indexed[key] = {**segment['actual_source_receipt'], 'polyline': segment['polyline']}
    monkeypatch.setattr(road, 'batch_receipt', indexed.get)
    road.fresh_only = True
    road.batch_started_at = min(s['received_at'] for s in segments)
    _verify_current_job_roads(result, road)
    target = segments[0] if foreign_on == 'outer' else next(iter(indexed.values()))
    target['request']['endpoint'] = DRIVING['BAIDU'][0]
    with pytest.raises(ApiError) as exc:
        _verify_current_job_roads(result, road)
    assert exc.value.code == 'CURRENT_ROAD_REQUIRED'


@pytest.mark.parametrize('provider', ['BAIDU', 'TENCENT'])
@pytest.mark.parametrize('mode', ['TRUCK', 'DRIVING'])
def test_manual_worker_routes_with_selected_vendor_only(basis, runner, monkeypatch, provider, mode):
    client, warehouse, _, first, second, vehicle = basis
    settings = runner.settings
    settings.planning_road_source = 'LIVE'
    settings.planning_route_mode = mode
    settings.truck_live_calls_enabled = settings.driving_live_calls_enabled = True
    settings.amap_web_service_key = SecretStr('NO_AMAP_FALLBACK')
    calls = []
    endpoint, strategy = (TRUCK if mode == 'TRUCK' else DRIVING)[provider]

    def respond(request):
        calls.append(str(request.url).split('?')[0])
        assert request.url.params['ak' if provider == 'BAIDU' else 'key'] == 'MOCK_WEB_A'
        item = {'duration': 1, 'distance': 1000, 'restriction': {'status': 0},
                'polyline': [31.20, 121.40, 0, 10000], 'steps': [{'path': '121.4,31.2;121.41,31.2'}]}
        return httpx.Response(200, json={'status': 0, 'result': {'restriction': {'type': 0}, 'routes': [item]}})

    original = TruckRoad.__init__

    def init(self, *args, **kwargs):
        kwargs['transport'] = httpx.MockTransport(respond)
        original(self, *args, **kwargs)

    monkeypatch.setattr(TruckRoad, '__init__', init)
    crs = 'BD09' if provider == 'BAIDU' else 'GCJ02'
    for i, entity in enumerate((warehouse, first, second)):
        kind = 'stores' if i else 'warehouses'
        updated = client.patch(f"/api/{kind}/{entity['id']}", json={
            'expected_revision': entity['revision'], 'crs': crs, 'longitude': f'121.4{i}', 'latitude': '31.2'})
        assert updated.status_code == 200
    add(client, 0, 'A', provider)
    draft = {'routes': [{'vehicle_id': vehicle['id'], 'task_ids': [first['id']]}],
             'common_ids': [second['id']], 'unassigned_ids': []}
    job = new_job(client, frozen(basis), kind='MANUAL', draft=draft, road_provider=provider)
    runner.run(runner.claim())
    done = client.get('/api/planning/jobs/' + job['id']).json()
    assert done['status'] == 'COMPLETED', done
    result = plan(client, done['plan_id'])['result']
    assert result['algorithm']['road_provider'] == provider and calls == [endpoint]
    assert result['check']['task_count'] == 2 and not result['confirmable']
    request = result['routes'][0]['segments'][0]['request']
    assert (request['endpoint'], request['strategy']) == (endpoint, strategy)
    assert request['origin']['crs'] == crs and request['destination']['crs'] == crs
    if crs == 'BD09':
        assert request['provider_origin']['crs'] == request['provider_destination']['crs'] == 'GCJ02'
    assert 'MOCK_WEB' not in json.dumps(result) and 'NO_AMAP_FALLBACK' not in json.dumps(result)


@pytest.mark.parametrize('provider', ['BAIDU', 'TENCENT'])
def test_search_does_not_disclose_escaped_vendor_key(client, app, provider):
    login(client)
    add(client, 0, 'A', provider)
    item = {'name' if provider == 'BAIDU' else 'title': 'MOCK_WEB_A',
            'location': {'lng': 120.68, 'lat': 31.3}}
    raw = json.dumps({'status': 0, 'result' if provider == 'BAIDU' else 'data': [item]})
    escaped = raw.replace('MOCK_WEB_A', r'\u004dOCK_WEB_A')
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=escaped))
    app.state.map_search = MapSearchService(app.state.settings, transport=transport)
    response = client.get('/api/maps/search?q=测试地址')
    assert response.status_code == 502 and 'MOCK_WEB_A' not in response.text
