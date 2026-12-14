"""An unreachable directed edge is recoverable. A failed provider is not."""
from itertools import product

import httpx
import pytest

from app.api import ApiError
from app.plan_modes import strict_roads
from app.road_service import DrivingRoad, TruckRoad, load_fixture
from app.routing_engine import RoadError, optimize_manual
from app.vendor_roads import DRIVING, TRUCK
from test_amap_qps import truck_response
from test_deep_road_call_budget import NoWait
from test_driving_reference import AT, response as driving_response
from test_routing_engine import truck_data
from test_vendor_roads import configure, payload as vendor_response


@pytest.fixture(params=list(product(('AMAP', 'BAIDU', 'TENCENT'), ('DRIVING', 'TRUCK'))))
def service(request, settings):
    provider, mode = request.param
    configure(settings, provider)
    settings.planning_route_mode = mode
    truck = mode == 'TRUCK'
    if provider == 'AMAP':
        payload = truck_response() if truck else driving_response()
        container = (payload['data'] if truck else payload)['route']
        field = 'paths'
    else:
        payload = vendor_response(provider)
        container = payload['result']
        field = 'routes'
    calls = []

    def send(req):
        calls.append(str(req.url).split('?')[0])
        return httpx.Response(200, json=payload)

    adapter = TruckRoad if truck else DrivingRoad
    road = strict_roads(adapter(settings, fresh_only=True, limiter=NoWait(), transport=httpx.MockTransport(send)))
    try:
        yield road, payload, container, field, calls
    finally:
        road.close()


@pytest.mark.parametrize('count', [None, '0', 0])
def test_explicit_empty_candidates_are_road_conflicts_not_service_failures(service, count):
    road, payload, container, field, calls = service
    container[field] = []
    if count is not None:
        payload['count'] = count
        container['count'] = count
    with pytest.raises(RoadError) as caught:
        road.segment(*truck_data(), AT)
    assert caught.value.code == 'ROAD_NO_PATH' and '路段' in caught.value.message
    assert len(calls) == 1 and road.service_error is None
    assert road.stats()['no_path_count'] == 1 and road.failures == 0 and not road.local


def test_optimizer_can_take_the_other_order_without_switching_provider_or_mode(service):
    road, payload, container, field, calls = service
    provider = road.settings.road_provider
    endpoint = (DRIVING if isinstance(road, DrivingRoad) else TRUCK)[provider][0]

    def first_edge_closed(request):
        calls.append(str(request.url).split('?')[0])
        if len(calls) == 1:
            candidates = container[field]
            container[field] = []
            reply = httpx.Response(200, json=payload)
            container[field] = candidates
            return reply
        return httpx.Response(200, json=payload)

    road.transport = httpx.MockTransport(first_edge_closed)
    vehicle, origin, destination = truck_data()
    body = load_fixture('MIXED_56')
    body['vehicles'][0].update(vehicle, id='V10')
    body['warehouses'][0].update(origin)
    for i, task in enumerate(body['tasks'][:2]):
        task.update(destination, id=task['id'], longitude=f'121.5{i}')
    draft = dict(routes=[dict(vehicle_id='V10', task_ids=['A', 'B'])], common_ids=['C', 'D'], unassigned_ids=[])
    result = optimize_manual(body, draft, road)
    assert result['routes'][0]['task_ids'] == ['B', 'A'] and result['fees_complete']
    assert not result['confirmable'] and calls == [endpoint] * 3
    assert road.service_error is None and road.no_path_count == 1


@pytest.mark.parametrize('defect', [
    'denied', 'missing', 'null', 'wrong_type', 'bad_candidate', 'contradictory_count',
    'invalid_count', 'bad_geometry', 'overflow', 'boolean_distance',
])
def test_service_fault_is_fatal_even_if_other_candidates_could_exist(service, defect):
    road, payload, container, field, calls = service
    if defect == 'denied':
        payload.update(status='101', errcode=10001, infocode='10001', info='PRIVATE_SECRET')
        container[field] = []
    elif defect == 'missing':
        del container[field]
    elif defect == 'null':
        container[field] = None
    elif defect == 'wrong_type':
        container[field] = {}
    elif defect == 'bad_candidate':
        container[field] = [None]
    elif defect == 'contradictory_count':
        container[field] = []
        container['count'] = '1'
    elif defect == 'invalid_count':
        container[field] = []
        payload['count'] = False
    elif defect == 'bad_geometry':
        container[field][0].update(steps=[{'polyline': 123, 'path': 123}], polyline=[1, 3, 5])
    elif defect == 'overflow':
        container[field][0]['distance'] = 10**400
    else:
        container[field][0]['distance'] = True
    for _ in range(2):
        with pytest.raises(ApiError) as caught:
            road.segment(*truck_data(), AT)
        assert caught.value.code == ('ROAD_API_ERROR' if defect == 'denied' else 'ROAD_RESPONSE')
        assert 'PRIVATE_' not in caught.value.message
    assert len(calls) == 1 and road.no_path_count == 0 and road.failures == 1 and not road.local


@pytest.mark.parametrize('error', [httpx.RemoteProtocolError, httpx.ReadTimeout])
def test_transport_errors_are_bounded_and_redacted(service, error):
    road, _, _, _, calls = service

    def interrupted(req):
        calls.append(req.url.host)
        raise error('PRIVATE_SECRET')

    road.transport = httpx.MockTransport(interrupted)
    with pytest.raises(ApiError) as caught:
        road.segment(*truck_data(), AT)
    assert caught.value.code in {'ROAD_HTTP_ERROR', 'ROAD_TIMEOUT'}
    assert 'PRIVATE_' not in caught.value.message and road.no_path_count == 0
    assert 1 <= len(calls) <= 2
