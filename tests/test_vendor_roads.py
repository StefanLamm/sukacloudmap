"""Offline provider contracts. Deliberately use different units and different CRS."""
import json
import logging

import httpx
from pydantic import SecretStr
import pytest

from app.map_service import MapSearchService
from app.planning_content import content_hash
from app.road_service import DrivingRoad, TruckRoad
from app.route_verification import DrivingCollector
from app.routing_engine import RoadError
from app.vendor_roads import DRIVING, TRUCK
from conftest import login
from test_deep_road_call_budget import NoWait
from test_driving_reference import AT
from test_map_profile_runtime import add
from test_plan_api import frozen, new_job, plan
from test_planning_worker_lifecycle import runner
from test_routing_engine import truck_data
from test_stage4 import basis


vendors = pytest.mark.parametrize('provider', ['BAIDU', 'TENCENT'])


def configure(settings, provider):
    settings.map_provider = provider
    settings.map_web_key = SecretStr('PRIVATE_' + provider)
    settings.amap_web_service_key = SecretStr('PRIVATE_AMAP')
    settings.truck_live_calls_enabled = settings.driving_live_calls_enabled = True


def payload(provider, restriction='ok'):
    if provider == 'BAIDU':
        route = dict(distance=1250.25, duration=75, steps=[{'path':'121.45,31.2;121.49,31.21;121.5,31.2'}])
        result = dict(routes=[route], restriction={'type': '0' if restriction=='ok' else '1'})
    else:
        route = dict(distance=1250.25, duration=1.25, polyline=[31.2,121.45,10000,40000,-10000,10000],
                     restriction={'status': 3 if restriction=='ok' else 4})
        result = dict(routes=[route])
    return {'status':0, 'result':result}


@vendors
@pytest.mark.parametrize('truck', [False, True])
def test_http_contract_units_profile_and_proof(settings, provider, truck, caplog):
    caplog.set_level(logging.INFO, logger='httpx')
    configure(settings, provider)
    car, origin, destination = truck_data()
    seen = []
    endpoint, strategy = (TRUCK if truck else DRIVING)[provider]
    def respond(request):
        seen.append(str(request.url).split('?')[0])
        params = request.url.params
        assert params['ak' if provider == 'BAIDU' else 'key'] == 'PRIVATE_' + provider
        assert 'PRIVATE_AMAP' not in str(request.url)
        assert params['origin' if provider == 'BAIDU' else 'from'] == '31.200000,121.450000'
        if truck:
            assert params['weight']=='8' and params['height']=='2.8' and params['axle_count']=='2'
            assert params['plate_color']==('0' if provider == 'BAIDU' else '1')
            assert params.get('plate_province','') + params['plate_number'] == car['plate']
        else:
            assert not {'height','plate_number','weight','size'}.intersection(params)
        return httpx.Response(200, json=payload(provider))
    cls = TruckRoad if truck else DrivingRoad
    road = cls(settings, fresh_only=True, limiter=NoWait(), transport=httpx.MockTransport(respond))
    item = road.segment(car, origin, destination, AT)
    assert item['meters'] == 1251 and item['seconds'] == 75 and not item['verified']
    assert item['polyline'] == [[121.45,31.2],[121.49,31.21],[121.5,31.2]]
    assert item['request']['endpoint'] == road.stats()['endpoint'] == endpoint
    assert item['request']['strategy'] == strategy
    assert 'PRIVATE_' not in json.dumps(item) + caplog.text + json.dumps(road.stats())
    if truck:
        assert item['time_status']=='TIME_UNVERIFIED'
        assert road.segment(car, origin, destination, AT) == item
    else:
        key = content_hash(road.provider_request(origin, destination))
        assert key != content_hash(DrivingRoad.reference_request(origin, destination))
        assert road.batch_metric(key)['meters']==1251
        collector = DrivingCollector(road, lambda:False, lambda:None)
        try:
            rebound = collector.segment({**car, 'id':'another'}, origin, destination, AT)
            assert rebound['request']['endpoint']==endpoint and rebound['provider_cache_key']==key
            assert rebound['provider_evidence_hash']==item['evidence_hash']
        finally:
            collector.close()
    assert seen == [endpoint]


@vendors
@pytest.mark.parametrize('bad', ['restriction','absent','invalid','denied','missing_key','off','broken_geometry'])
def test_unusable_truck_data_never_becomes_a_route(provider, settings, bad):
    configure(settings, provider)
    car, origin, destination = truck_data()
    response = payload(provider, 'restricted' if bad=='restriction' else 'ok')
    result = response['result']
    calls = []
    if bad == 'absent':
        result.pop('restriction', None)
        result['routes'][0].pop('restriction', None)
    if bad == 'invalid':
        result['routes'][0]['duration']='NaN'
    if bad == 'denied':
        response = dict(status=101, message='PRIVATE_' + provider)
    if bad == 'missing_key':
        settings.map_web_key = None
    if bad == 'off':
        settings.truck_live_calls_enabled = False
    if bad == 'broken_geometry':
        result['routes'][0].update(polyline=[31,121,40],steps=[{'path':'NA'}])
    def respond(request):
        calls.append(request.url.host)
        return httpx.Response(200, json=response)
    road = TruckRoad(settings, fresh_only=True, production_planning=True,
                     limiter=NoWait(), transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(RoadError) as caught:
            road.segment(car, origin, destination, AT)
        assert 'PRIVATE_' not in str(caught.value) and not road.local
        assert len(calls) == (0 if bad in ('missing_key','off') else 1)
        assert 'tsapi.amap.com' not in calls
    finally:
        road.close()


@vendors
def test_active_address_lookup_and_switch_guard(client, app, provider):
    login(client)
    calls = []
    def respond(request):
        calls.append(request.url.host)
        assert request.url.params['ak' if provider=='BAIDU' else 'key']=='MOCK_WEB_VENDOR'
        row = {'location': {'lng':120.4,'lat':31.42}, 'address':'江苏省苏州市', 'city':'苏州市',
               'name' if provider == 'BAIDU' else 'title':'演示地址'}
        return httpx.Response(200, json={'status':0, 'result' if provider=='BAIDU' else 'data':[row]})
    app.state.map_search = MapSearchService(app.state.settings, transport=httpx.MockTransport(respond))
    add(client, 0, 'VENDOR', provider)
    query = '/api/maps/search?q=演示地址&provider='
    assert client.get(query + 'AMAP').status_code == 409
    for _ in range(2):
        found = client.get(query + provider)
        assert found.status_code == 200 and found.json()['items'][0]['name'] == '演示地址'
        assert 'MOCK_' not in found.text
    assert calls==['api.map.baidu.com' if provider=='BAIDU' else 'apis.map.qq.com']


def test_no_cross_vendor_seed_or_cache(settings):
    car, a, b = truck_data()
    cache = {}
    for provider in ['BAIDU', 'TENCENT']:
        configure(settings, provider)
        road = DrivingRoad(settings, cache_get=cache.get, cache_put=cache.__setitem__,
                           limiter=NoWait(), transport=httpx.MockTransport(lambda _:httpx.Response(200,json=payload(provider))))
        assert not road.seed_reference_cache(list(cache.values()))
        assert not road.known_segment(a,b) and not road.graph
        assert road.segment(car,a,b,AT)['request']['endpoint'] == DRIVING[provider][0]
        assert road.calls == 1


@vendors
def test_deep_automatic_uses_selected_vendor_through_final_validation(basis, runner, monkeypatch, provider):
    client, warehouse, _, first, second, _ = basis
    settings = runner.settings
    settings.planning_route_mode, settings.planning_road_source = 'DRIVING', 'LIVE'
    settings.driving_live_calls_enabled = True
    settings.amap_web_service_key = SecretStr('DO_NOT_USE')
    calls = []
    def respond(request):
        calls.append(str(request.url).split('?')[0])
        assert 'DO_NOT_USE' not in str(request.url)
        return httpx.Response(200, json=payload(provider))
    original = DrivingRoad.__init__
    def init(self, *args, **kwargs):
        original(self, *args, **kwargs, transport=httpx.MockTransport(respond), limiter=NoWait())
    monkeypatch.setattr(DrivingRoad,'__init__', init)
    for i, entity in enumerate((warehouse, first, second)):
        kind = 'stores' if i else 'warehouses'
        updated = client.patch(f"/api/{kind}/{entity['id']}", json={
            'expected_revision':entity['revision'], 'crs':'BD09' if provider=='BAIDU' else 'GCJ02',
            'longitude':f'121.4{i}', 'latitude':'31.2'})
        assert updated.status_code==200
    add(client, 0, 'VENDOR', provider)
    created = new_job(client, frozen(basis), budget_seconds=3, road_provider=provider)
    runner.run(runner.claim())
    job = client.get('/api/planning/jobs/'+created['id']).json()
    assert job['status']=='COMPLETED', job
    saved = plan(client,job['plan_id'])['result']
    assert saved['algorithm']['road_provider']==provider and set(calls)=={DRIVING[provider][0]}
    assert saved['routes'] and saved['algorithm']['final_validation']['fresh'] and not saved['confirmable']
    for route in saved['routes']:
        for segment in route['segments']:
            assert segment['request']['endpoint']==DRIVING[provider][0]
            assert segment['actual_source_receipt']['request']['endpoint']==DRIVING[provider][0]
