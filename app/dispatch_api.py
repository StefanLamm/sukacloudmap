"""Read-only trials for a frozen version. No jobs, road-cache writes or versions."""
from datetime import datetime
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request
from pydantic import Field
from sqlalchemy.orm import Session

from app.api import ApiError, Identity, authenticated, database
from app.coordinates import provider_point
from app.dispatch_service import DispatchLocks, insertion_options, preview_dispatch, validate_dispatch
from app.map_profiles import effective_settings
from app.models import InputSnapshot
from app.plan_api import Draft, Payload, _validate_delivery_modes, get_plan
from app.plan_modes import MODE_LABELS, PROVIDERS, require_service, settings_for_plan, strict_roads
from app.plan_queries import verified_body
from app.planning_content import content_hash
from app.planning_inputs import snapshot_delivery_modes_current
from app.road_service import DrivingRoad, SyntheticRoad, TruckRoad, road_request
from app.routing_engine import StopSearch
from app.vendor_roads import DRIVING, TRUCK

router = APIRouter(prefix='/api/planning')
TRIAL_WALL_SECONDS = 90


class Trial(Payload):
    draft: Draft
    road_provider: Literal['AMAP', 'BAIDU', 'TENCENT'] | None = None
    locks: DispatchLocks = Field(default_factory=DispatchLocks)


class Insertion(Trial):
    task_id: str = Field(min_length=1, max_length=36)
    vehicle_id: str = Field(min_length=1, max_length=36)


def _reusable(route, data, road, settings):
    """Verify the complete chain of vehicle, coordinates, time and road receipts."""
    if route.get('fee') is None or not len(route['segments']) == len(route['task_ids']) == len(route['stops']):
        return False
    vehicle = data['vehicles'][route['vehicle_id']]
    origin = data['warehouses'][vehicle['warehouse_id']]
    leave = datetime.fromisoformat(origin['earliest_departure_at']).isoformat()
    driving = settings.planning_route_mode == 'DRIVING'
    grid = settings.planning_road_source == 'TEST_GRID'
    source = 'FIXTURE' if grid else 'DRIVING' if driving else 'LIVE'
    provider = settings.road_provider
    strategy = 11 if grid else (DRIVING if driving else TRUCK)[provider][1]
    for item, segment, stop in zip(route['task_ids'], route['segments'], route['stops']):
        target = data['tasks'][item]
        expected = road_request(vehicle, origin, target, leave, source, strategy, provider=provider)
        request = segment.get('request', {})
        if grid:
            expected.update(fixture_id='UAT_GRID_V1', input_hash=road.input_hash)
        else:
            if (driving and (origin.get('crs') != 'GCJ02' or target.get('crs') != 'GCJ02')
                    or not driving and provider != 'AMAP'):
                try:
                    expected.update(coordinate_policy='EXPLICIT_REFERENCE_CONVERSION_TO_GCJ02',
                                    provider_origin=provider_point(origin), provider_destination=provider_point(target),
                                    coordinate_conversion='coordtransform-2.1.2-reference')
                except (KeyError, TypeError, ValueError):
                    return False
            received = segment.get('received_at')
            if type(received) is not int or not 0 <= int(time.time()) - received < 3600:
                return False
            if driving and not DrivingRoad.valid_reference(segment):
                return False
        if (segment.get('source') != source or request != expected or stop['task_id'] != item
                or content_hash({k: v for k, v in segment.items() if k != 'evidence_hash'}) != segment.get('evidence_hash')):
            return False
        origin, leave = target, stop['departure_at']
    return True


def _run_trial(db, request, plan_id, payload):
    parent = get_plan(db, plan_id)
    saved = verified_body(parent)
    snapshot = db.get(InputSnapshot, parent.snapshot_id)
    if (not snapshot or parent.delivery_date != snapshot.delivery_date or parent.group_id != snapshot.group_id
            or saved.get('snapshot_id') != snapshot.id or saved.get('input_hash') != snapshot.content_hash):
        raise ApiError(422, 'SNAPSHOT_MISMATCH', '来源方案与冻结输入不一致，请重新规划。')
    body = verified_body(snapshot)
    if (body.get('delivery_date') != snapshot.delivery_date or body.get('group_id') != snapshot.group_id
            or body != saved.get('input')):
        raise ApiError(422, 'SNAPSHOT_MISMATCH', '方案与冻结输入的配送日期、需求分组或内容不一致。')
    if not snapshot_delivery_modes_current(db, body):
        raise ApiError(409, 'INPUT_CHANGED', '门店配送方式已变化，请重新冻结输入后规划。')
    draft = payload.draft.model_dump()
    data, locks = validate_dispatch(body, draft, payload.locks.model_dump())
    _validate_delivery_modes(body, payload.draft)
    settings = settings_for_plan(db, effective_settings(request.app.state.settings, db), parent)
    provider, mode = settings.road_provider, settings.planning_route_mode
    if payload.road_provider and payload.road_provider != provider:
        raise ApiError(409, 'ROAD_POLICY_CHANGED', '地图服务已切换，请刷新页面后重新提交。')
    require_service(settings)
    db.rollback()  # Release the POST transaction before any external request.
    deadline = time.monotonic() + TRIAL_WALL_SECONDS

    def control():
        if time.monotonic() >= deadline:
            raise StopSearch('WALL_BUDGET')

    if settings.planning_road_source == 'TEST_GRID':
        road = SyntheticRoad(data)
    else:
        adapter = DrivingRoad if mode == 'DRIVING' else TruckRoad
        road = strict_roads(adapter(settings, fresh_only=True, production_planning=True,
                                    wall_deadline=deadline, network_control=control))
    try:
        if isinstance(payload, Insertion):
            output = insertion_options(data, draft, locks, payload.task_id, payload.vehicle_id, road, control)
        else:
            previous = saved['result']
            policy = previous.get('algorithm', {})
            same = policy.get('road_provider') == provider and policy.get('route_mode') == mode

            def reusable(route):
                return same and _reusable(route, data, road, settings)

            output = preview_dispatch(data, draft, previous, road, reusable, control)
            output['result']['algorithm'].update(route_mode=mode, road_provider=provider)
        control()
        if effective_settings(request.app.state.settings, db).road_provider != provider:
            raise ApiError(409, 'ROAD_POLICY_CHANGED', '试算期间地图服务已切换，请重新试算。')
        return output
    except StopSearch:
        raise ApiError(504, 'WALL_BUDGET',
                       f'{PROVIDERS[provider]} · {MODE_LABELS[mode]}路径试算超时，已取消本次试算。'
                       '请检查「工作空间 → API接口」或缩小调整范围后重试。') from None
    finally:
        if hasattr(road, 'close'):
            road.close()


@router.post('/plans/{plan_id}/preview')
def preview(plan_id: str, payload: Trial, request: Request,
            identity: Identity = Depends(authenticated), db: Session = Depends(database)):
    return _run_trial(db, request, plan_id, payload)


@router.post('/plans/{plan_id}/insertions')
def insertions(plan_id: str, payload: Insertion, request: Request,
               identity: Identity = Depends(authenticated), db: Session = Depends(database)):
    return _run_trial(db, request, plan_id, payload)
