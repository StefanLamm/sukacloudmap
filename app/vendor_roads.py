"""Fixed Web Service adapters. Never forward an AMap key to another service."""
from decimal import Decimal, InvalidOperation, ROUND_CEILING
import math

import httpx

from app.coordinates import provider_point
from app.routing_engine import RoadError


# Endpoint and policy form part of every measurement key, including replay.
DRIVING = {
    'AMAP': ('https://restapi.amap.com/v5/direction/driving', 32),
    'BAIDU': ('https://api.map.baidu.com/direction/v2/driving', 0),
    'TENCENT': ('https://apis.map.qq.com/ws/direction/v1/driving/', 'LEAST_TIME,REAL_TRAFFIC'),
}
TRUCK = {
    'AMAP': ('https://tsapi.amap.com/v1/logistics/transport/route/direction/truck', 11),
    'BAIDU': ('https://api.map.baidu.com/logistics_direction/v1/truck', 0),
    'TENCENT': ('https://apis.map.qq.com/ws/direction/v1/trucking', 1),
}


def first_route(candidates, *containers):
    """Call only after the provider has explicitly reported success.

    Missing or contradictory responses must stop the job. An explicit
    empty list is a valid answer about this one directed road segment.
    """
    if not isinstance(candidates, list):
        raise ValueError()
    for row in containers:
        for field in ('count', 'route_count', 'path_count', 'total'):
            if field not in row:
                continue
            count = row[field]
            if isinstance(count, str) and count.isascii() and count.isdecimal():
                count = int(count)
            if type(count) is not int or count < 0 or bool(count) != bool(candidates):
                raise ValueError()
    if not candidates:
        raise RoadError('ROAD_NO_PATH', '当前路段没有可通行的路线，请调整站序或更换车辆。')
    if not isinstance(candidates[0], dict):
        raise ValueError()
    return candidates[0]


def _location(point):
    p = provider_point(point)
    return f"{p['latitude']:.6f},{p['longitude']:.6f}"


def _parameters(settings, origin, destination, vehicle):
    start, end = _location(origin), _location(destination)
    secret = settings.map_web_key.get_secret_value()
    vendor = settings.road_provider
    if vendor == 'BAIDU':
        params = dict(ak=secret, origin=start, destination=end, coord_type='gcj02', ret_coordtype='gcj02',
                      tactics=0, output='json')
        if vehicle is None:
            params['steps_info'] = 1
            return params
        color = {'BLUE': 0, 'YELLOW': 1, 'BLACK': 2, 'WHITE': 3, 'GREEN': 4}.get(vehicle['plate_color'])
        if color is None:
            raise RoadError('TRUCK_PROVIDER_RANGE', '百度货车服务无法匹配此车牌颜色，请核对车辆资料。')
        if float(vehicle['height_m']) > 10 or float(vehicle['width_m']) > 10 or vehicle['axles'] > 50:
            raise RoadError('TRUCK_PROVIDER_RANGE', '车辆参数超出百度货车服务范围。')
        params.update(plate_province=vehicle['plate'][:1], plate_number=vehicle['plate'][1:], plate_color=color,
                      truck_type=vehicle['size'], power_type={0: 0, 1: 3, 2: 4}[vehicle['cartype']],
                      load_weight=math.ceil(float(vehicle['rated_load_t'])))
    elif vendor == 'TENCENT':
        params = {'key': secret, 'from': start, 'to': end, 'output': 'json'}
        if vehicle is None:
            params['policy'] = DRIVING[vendor][1]
            return params
        color = {'BLUE': 1, 'YELLOW': 2, 'BLACK': 3, 'WHITE': 4, 'GREEN': 5, 'YELLOW_GREEN': 6}.get(vehicle['plate_color'])
        if color is None:
            raise RoadError('TRUCK_PROVIDER_RANGE', '腾讯货车服务无法匹配此车牌颜色，请核对车辆资料。')
        params.update(size=vehicle['size'], load=vehicle['rated_load_t'], plate_number=vehicle['plate'],
                      plate_color=color, policy=TRUCK[vendor][1], no_polyline=0,
                      energy_type={0: 0, 1: 3, 2: 2}[vehicle['cartype']])
    else:
        raise ValueError('Unsupported provider')
    params.update(height=vehicle['height_m'], length=vehicle['length_m'], width=vehicle['width_m'],
                  weight=vehicle['full_gross_t'], axle_count=vehicle['axles'])
    return params


def _geometry(provider, route):
    points = []
    def append(x, y):
        if not math.isfinite(x + y) or abs(x) > 180 or abs(y) > 90:
            raise ValueError()
        if not points or points[-1] != [x, y]:
            points.append([x, y])

    if provider == 'BAIDU':
        for step in route['steps']:
            for pair in step['path'].split(';'):
                if pair:
                    lng, lat = pair.split(',')
                    append(float(lng), float(lat))
    else:
        # Tencent stores the first lat/lng pair as degrees, then signed
        # differences in millionths, each relative to the previous point.
        values = route['polyline']
        if (not isinstance(values, list) or len(values) < 4 or len(values) % 2
                or any(type(v) not in (int, float) for v in values)):
            raise ValueError()
        lat, lng = values[:2]
        append(lng, lat)
        for i in range(2, len(values), 2):
            lat += values[i] / 1_000_000
            lng += values[i+1] / 1_000_000
            append(round(lng, 7), round(lat, 7))
    if len(points) < 2:
        raise ValueError()
    return points


def _units(value, factor=1):
    metric = Decimal(str(value))
    if not metric.is_finite() or not 0 <= metric <= 10**9:
        raise ValueError()
    return int((metric * factor).to_integral_value(rounding=ROUND_CEILING))


def _read(response, provider, truck):
    if response.status_code == 429:
        raise RoadError('ROAD_QPS_LIMIT', '当前地图算路请求较多，请稍后重试。')
    if response.status_code != 200:
        raise RoadError('ROAD_HTTP_ERROR', '当前地图算路请求失败，请检查服务权限。')
    if len(response.content) > 8 * 1024 * 1024:
        raise ValueError()
    payload = response.json()
    if str(payload['status']) != '0':
        raise RoadError('ROAD_API_ERROR', '当前地图的算路权限、额度或车辆参数未通过校验。')
    result = payload['result']
    route = first_route(result['routes'], payload, result)
    meters = _units(route['distance'])
    seconds = _units(route['duration'], 60 if provider == 'TENCENT' else 1)
    points = _geometry(provider, route)
    if truck:
        # Malformed restriction evidence is distinct from reported restrictions.
        flag = (result['restriction']['type'] if provider == 'BAIDU'
                else route['restriction']['status'])
        if type(flag) not in (int, str) or not str(flag).isdigit():
            raise ValueError()
        # With the plate included, Tencent 3 reports avoidance, 4 means
        # unavoidable restrictions. Legacy 0 is at most a draft reference.
        allowed = {'0'} if provider == 'BAIDU' else {'0', '3'}
        if str(flag) not in allowed or route.get('restriction_tips'):
            raise RoadError('RESTRICTION_UNKNOWN', '货车限行未明确排除，请核对车牌、车辆参数及地图服务权限。')
    return meters, seconds, points


def measure(road, origin, destination, vehicle=None):
    """Use the existing job's shared pacing, deadlines, call budget and I/O accounting."""
    service = 'truck' if vehicle is not None else 'driving'
    provider = road.settings.road_provider
    endpoint = (TRUCK if vehicle is not None else DRIVING)[provider][0]
    try:
        params = _parameters(road.settings, origin, destination, vehicle)
        for attempt in range(2):
            road.check_network_control()
            if road.call_limit is not None and road.calls >= road.call_limit:
                raise RoadError('ROAD_CALL_BUDGET', '本次算路调用额度已用完。')
            try:
                response = road._provider_get(service, endpoint, params)
                road.check_network_control()
            except httpx.HTTPError:
                road.check_network_control()
                if attempt == 0:
                    road.pace(service, retry=attempt)
                    continue
                raise RoadError('ROAD_TIMEOUT', '地图算路服务超时或网络异常。') from None
            if attempt == 0 and response.status_code in (429, 502, 503, 504):
                road.pace(service, retry=attempt)
                continue
            return _read(response, provider, vehicle is not None)
    except RoadError as exc:
        if exc.code == 'ROAD_NO_PATH':
            road.no_path_count += 1
        elif exc.code not in {'CANCELLED', 'WALL_BUDGET', 'LIVE_CALLS_DISABLED', 'ROAD_CALL_BUDGET'}:
            road.failures += 1
        raise
    except (TypeError, KeyError, IndexError, ValueError, AttributeError, OverflowError, InvalidOperation):
        road.failures += 1
        raise RoadError('ROAD_RESPONSE', '地图算路数据不完整或格式无效。') from None
