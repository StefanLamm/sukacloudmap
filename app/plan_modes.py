"""Per-job route policy and immutable provenance for planning and dispatch."""
import json

import httpx
from sqlalchemy import select

from app.api import ApiError
from app.models import PlanningExecution, PlanningJob, PlanningJobSummary, PlanSummary, PlanVersion
from app.routing_engine import RoadError

MODE_LABELS = {'DRIVING': '普通驾车', 'TRUCK': '货车'}
PROVIDERS = {'AMAP': '高德地图', 'BAIDU': '百度地图', 'TENCENT': '腾讯地图'}
NOTICES = {
    'DRIVING': '普通驾车仅供参考，未核验货车限行和计划发车时刻，不能确认专车执行。',
    'TRUCK': '货车接口返回的路线仍需核验计划发车时刻和限行。未核验前不能确认专车执行。',
}
SERVICE_ERRORS = {
    'LIVE_CALLS_DISABLED': '实时服务开关未开启，请联系管理员启用相应算路服务',
    'LIVE_KEY_MISSING': '未配置 Web 服务 Key',
    'TRUCK_KEY_MISSING': '未配置货车服务 Key',
    'DRIVING_KEY_MISSING': '未配置驾车服务 Key',
    'ROAD_RESPONSE': '算路响应缺失或格式错误',
    'ROAD_API_ERROR': '鉴权、服务权限、额度或参数校验失败',
    'ROAD_HTTP_ERROR': '服务请求失败，请检查权限和网络',
    'ROAD_TIMEOUT': '服务超时或网络异常',
    'ROAD_QPS_LIMIT': '服务限流，请稍后重试',
    'ROAD_QPS_WAIT': '调用排队超时，请稍后重试',
    'ROAD_UNAVAILABLE': '服务不可用',
}


def with_mode(settings, mode):
    if not isinstance(mode, str) or mode not in MODE_LABELS:
        raise ApiError(422, 'ROUTE_MODE_UNKNOWN', '无法确认历史方案的路径方式，请先重新总规划。')
    return settings.model_copy(update={'planning_route_mode': mode})


def _service_error(settings, code, status=422):
    # Never reflect provider responses, URLs, keys or raw network exceptions.
    message = (f'{PROVIDERS[settings.road_provider]} · {MODE_LABELS[settings.planning_route_mode]}路径规划'
               f'已停止。{SERVICE_ERRORS[code]}。请在「工作空间 → API接口」检查配置后重试。')
    return ApiError(status, code, message)


def require_service(settings):
    if settings.planning_road_source == 'TEST_GRID':
        return
    if not settings.road_calls_enabled:
        raise _service_error(settings, 'LIVE_CALLS_DISABLED')
    if not settings.road_web_key or not settings.road_web_key.get_secret_value().strip():
        raise _service_error(settings, 'LIVE_KEY_MISSING')


def mode_capabilities(settings):
    modes = {}
    for mode, notice in NOTICES.items():
        selected = with_mode(settings, mode)
        available = True
        try:
            require_service(selected)
        except ApiError as exc:
            available, notice = False, exc.message
        modes[mode] = dict(available=available, notice=notice, qps=selected.road_qps,
                           truck_key_configured=bool(selected.road_web_key),
                           live_calls_enabled=selected.road_calls_enabled)
    return modes


def strict_roads(road):
    """Convert exhausted API failures to fatal errors before the solver can drop the edge."""
    if not hasattr(road, 'settings'):
        return road

    def checked(call):
        def invoke(*args, **kwargs):
            if road.service_error is not None:
                raise road.service_error
            try:
                return call(*args, **kwargs)
            except httpx.HTTPError:
                road.service_error = _service_error(road.settings, 'ROAD_HTTP_ERROR', 502)
                raise road.service_error from None
            except RoadError as exc:
                if exc.code not in SERVICE_ERRORS:
                    raise
                road.service_error = _service_error(road.settings, exc.code, 502)
                raise road.service_error from None
        return invoke

    road.service_error = None
    road.segment = checked(road.segment)
    road.preflight = checked(road.preflight)
    return road


def _record(raw, key):
    if not raw:
        return None, None
    try:
        record = json.loads(raw)
    except (ValueError, TypeError):
        return None, None
    if not isinstance(record, dict):
        return None, None
    mode, provider = record.get(key), record.get('road_provider')
    return (mode if isinstance(mode, str) and mode in MODE_LABELS else None,
            provider if isinstance(provider, str) and provider in PROVIDERS else None)


def lineage(db, day, group_id, ids):
    """Load only the page and its ancestors. Stop at each independent total plan."""
    plan = PlanVersion
    nodes = (select(plan.id, plan.version, plan.parent_id, plan.snapshot_id, plan.job_id, PlanningJob.kind)
             .select_from(plan).outerjoin(PlanningJob, PlanningJob.id == plan.job_id)
             .where(plan.delivery_date == day, plan.group_id == group_id))
    chain = nodes.where(plan.id.in_(ids)).cte('plan_lineage', recursive=True)
    # UNION deduplicates ancestors shared by multiple versions on the page.
    chain = chain.union(nodes.join(chain, plan.id == chain.c.parent_id).where(
        chain.c.kind.is_distinct_from('OPTIMIZE'), plan.snapshot_id == chain.c.snapshot_id,
        plan.version < chain.c.version))
    query = (select(chain, PlanningExecution.identity_json, PlanningJobSummary.budget, PlanSummary.road_source)
             .select_from(chain)
             .outerjoin(PlanningExecution, PlanningExecution.job_id == chain.c.job_id)
             .outerjoin(PlanningJobSummary, PlanningJobSummary.job_id == chain.c.job_id)
             .outerjoin(PlanSummary, PlanSummary.plan_id == chain.c.id)
             .order_by(chain.c.version))
    origins = {}
    for row in db.execute(query):
        mode, provider = _record(row.identity_json, 'mode')
        requested, vendor = _record(row.budget, 'route_mode')
        mode = mode or requested
        provider = provider or vendor
        receipt = {'DRIVING': 'DRIVING', 'LIVE': 'TRUCK'}.get(row.road_source)
        if row.kind == 'OPTIMIZE' or not row.parent_id:
            root = row.version
        else:
            inherited, previous, root, previous_receipt = origins.get((row.parent_id, row.snapshot_id), (None,) * 4)
            mode = mode or inherited
            provider = provider or previous
            receipt = receipt or previous_receipt
        origins[row.id, row.snapshot_id] = mode, provider, root, receipt
    return {key: (mode or receipt, provider, root) for (key, _), (mode, provider, root, receipt)
            in origins.items() if key in ids}


def plan_metadata(db, row, result=None, *, origin=None):
    if result is None:
        from app.plan_queries import verified_body
        result = verified_body(row)['result']
    algorithm = result.get('algorithm') or {}
    if origin is None and not all(algorithm.get(k) for k in ('route_mode', 'road_provider', 'root_version')):
        origin = lineage(db, row.delivery_date, row.group_id, {row.id})[row.id]
    return route_metadata(result, origin)


def route_metadata(result, origin):
    algorithm = result.get('algorithm') or {}
    inherited, vendor, total = origin or (None, None, None)
    mode = algorithm.get('route_mode') or inherited
    provider = algorithm.get('road_provider') or vendor
    root = algorithm.get('root_version') or total
    source = result.get('road_source')
    if not mode:
        mode = {'DRIVING': 'DRIVING', 'LIVE': 'TRUCK'}.get(source)
        if not mode and source == 'UNVERIFIED':
            evidence = {s.get('source') for r in result.get('routes', []) for s in r['segments']}
            if evidence == {'LIVE'}:
                mode = 'TRUCK'
    status = {'FIXTURE': 'FIXTURE', 'COMMON_ONLY': 'COMMON_ONLY', 'DRIVING': 'REFERENCE',
              'LIVE': 'VERIFIED'}.get(source, 'UNVERIFIED')
    return dict(route_mode=mode, road_provider=provider, root_version=root if mode else None, verification_status=status)


def settings_for_plan(db, settings, parent):
    return with_mode(settings, plan_metadata(db, parent)['route_mode'])
