from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api import ApiError, Identity, authenticated, database, event
from app.map_profiles import effective_settings
from app.models import InputSnapshot, PlanningJob, PlanVersion, now
from app.plan_export import export_xlsx
from app.dispatch_service import DispatchLocks, validate_dispatch
from app.plan_modes import mode_capabilities, plan_metadata, require_service, with_mode
from app.plan_service import append_version
from app.planning_execution import admit, expire_queued
from app.plan_queries import detail, expect_head, job_detail, job_view, recent_jobs, progress_page, verified_body, version_page
from app.planning_budget import (DEFAULT_MANUAL_BUDGET_SECONDS, DEFAULT_PLANNING_BUDGET_SECONDS,
                                 MAX_PLANNING_BUDGET_SECONDS, PLANNING_BUDGET_OPTIONS,
                                 default_wall_wait_policy, planning_wall_budget_seconds)
from app.planning_inputs import encode, input_context, snapshot_delivery_modes_current, snapshot_input_is_current
from app.road_service import FixtureRoad, load_fixture
from app.auto_dedicated import allocate_dedicated
from app.routing_engine import (check_result, compare_manual, delivery_mode_conflict,
                                normalize, optimize, optimize_manual, recalculate)

router=APIRouter(prefix='/api/planning')


class Payload(BaseModel):
    model_config=ConfigDict(extra='forbid',strict=True)


class RouteChoice(Payload):
    vehicle_id: str=Field(min_length=1,max_length=36)
    task_ids: list[str]=Field(max_length=10000)


class Draft(Payload):
    routes: list[RouteChoice]=Field(max_length=50)
    common_ids: list[str]=Field(max_length=10000)
    unassigned_ids: list[str]=Field(max_length=10000)
    auto_dedicated_ids: list[str]=Field(default_factory=list,max_length=10000)


class NewJob(Payload):
    group_id: str | None=Field(default=None,max_length=36)
    snapshot_id: str=Field(max_length=36)
    expected_head: int=Field(ge=0)
    kind: Literal['OPTIMIZE','MANUAL']='OPTIMIZE'
    draft: Draft | None=None
    parent_id: str | None=Field(default=None,max_length=36)
    budget_seconds: int=Field(
        default_factory=lambda data: DEFAULT_PLANNING_BUDGET_SECONDS if data['kind']=='OPTIMIZE' else DEFAULT_MANUAL_BUDGET_SECONDS,
        ge=1,le=MAX_PLANNING_BUDGET_SECONDS,
    )
    wall_budget_seconds: float | None=Field(default=None,ge=1,le=28800,allow_inf_nan=False)
    call_limit: int | None=Field(default=None,ge=0)
    seed: int=Field(default=0,ge=0,le=2147483647)
    note: str=Field(default='',max_length=240)
    optimize_routes: bool=False
    optimize_remaining: bool=False
    locks: DispatchLocks | None=None
    route_mode: Literal['DRIVING','TRUCK'] | None=None
    refresh_roads: bool=False
    # Optional for existing clients. The server chooses the actual provider.
    road_provider: Literal['AMAP','BAIDU','TENCENT'] | None=None

    @field_validator('call_limit', mode='before')
    @classmethod
    def production_has_no_total_call_ceiling(cls, value):
        # Accept old clients without retaining their obsolete total ceilings.
        # Strict invalid types/negative values still reach normal validation.
        return None if value is None or (isinstance(value, int) and not isinstance(value, bool) and value >= 0) else value


class VersionAction(Payload):
    expected_head: int=Field(ge=0)
    note: str=Field(default='',max_length=240)


def _validate_delivery_modes(body, draft):
    """Reject prohibited choices before queueing a road calculation."""
    tasks = normalize(body)['tasks']
    if draft is None:
        for task in tasks.values():
            mode = task['delivery_mode']
            if mode == 'COMMON_ONLY' and task['common_unit_price'] is None:
                raise ApiError(422, 'DELIVERY_PRICE_MISSING', f"门店 {task['code']} 仅允许共配，请配置共配单价后重新冻结。")
            if mode == 'DEDICATED_ONLY' and not task['quote']:
                raise ApiError(422, 'DELIVERY_PRICE_MISSING', f"门店 {task['code']} 仅允许专车配送，请配置有效专车报价后重新冻结。")
        return
    dedicated = set(draft.auto_dedicated_ids)
    for route in draft.routes:
        dedicated.update(route.task_ids)
    for ids, by_car in ((dedicated, True), (draft.common_ids, False)):
        for task_id in ids:
            task = tasks.get(task_id)
            if task and (issue := delivery_mode_conflict(task, dedicated=by_car)):
                raise ApiError(422, issue['code'], issue['message'], [issue])


def get_plan(db,plan_id):
    row=db.get(PlanVersion,plan_id)
    if not row: raise ApiError(404,'PLAN_NOT_FOUND','方案版本不存在。')
    return row


@router.get('/capabilities')
def capabilities(request:Request,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    s=effective_settings(request.app.state.settings, db)
    return {'route_modes':mode_capabilities(s),'truck_key_configured':bool(s.road_web_key),'live_calls_enabled':s.road_calls_enabled,
            'road_source':s.planning_road_source,'route_mode':s.planning_route_mode,'road_provider':s.road_provider,
            'max_calls':None,'total_call_policy':'PRODUCTION_UNLIMITED',
            'max_budget_seconds':MAX_PLANNING_BUDGET_SECONDS,
            'default_budget_seconds':DEFAULT_PLANNING_BUDGET_SECONDS,
            'default_wall_budget_seconds':planning_wall_budget_seconds(DEFAULT_PLANNING_BUDGET_SECONDS),
            'planning_budget_options':[{'budget_seconds':seconds,'label':label}
                                       for seconds,label in PLANNING_BUDGET_OPTIONS],
            'wall_wait_policy':default_wall_wait_policy(),
            'automatic_workflow':'DEEP_PORTFOLIO','automatic_road_verification':True,
            'qps':s.road_qps,'live_time_verified':False,
            'notice':'普通驾车参考：未核验货车限行及计划发车时刻，路线、时序和费用需人工核对，不能确认执行。' if s.planning_route_mode=='DRIVING' else '固定样例已开放；实际货车道路需要独立验证指定发车时间、车牌颜色与限行能力。未核验的专车阻止确认。'}


@router.post('/jobs',status_code=202)
def create_job(payload:NewJob,request:Request,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    snapshot=db.get(InputSnapshot,payload.snapshot_id)
    if snapshot is None: raise ApiError(404,'SNAPSHOT_NOT_FOUND','规划输入快照不存在。')
    if payload.group_id != snapshot.group_id:
        raise ApiError(422,'GROUP_MISMATCH','请选择快照所属的需求分组。')
    body=verified_body(snapshot); latest=expect_head(db,snapshot.delivery_date,payload.expected_head,snapshot.group_id)
    if payload.kind=='OPTIMIZE' and not snapshot_input_is_current(
            db,snapshot,input_context(db,snapshot.delivery_date,group_id=snapshot.group_id),body=body):
        raise ApiError(409,'INPUT_CHANGED','输入已变化，请先重新冻结当日快照。')
    if payload.kind=='MANUAL' and payload.draft is None: raise ApiError(422,'DRAFT_REQUIRED','请提交人工调整内容。')
    if payload.kind == 'MANUAL' and not snapshot_delivery_modes_current(db, body):
        raise ApiError(409, 'INPUT_CHANGED', '门店配送方式已变化，请重新冻结输入后规划。')
    _validate_delivery_modes(body, payload.draft if payload.kind == 'MANUAL' else None)
    manual = payload.kind == 'MANUAL'
    if manual and payload.route_mode is not None:
        raise ApiError(422, 'ROUTE_MODE_INHERITED', '人工调整沿用来源总规划的路径方式，请勿覆盖。')
    if payload.optimize_remaining or payload.locks is not None:
        if not manual or not payload.parent_id:
            raise ApiError(422, 'PLAN_PARENT_REQUIRED', '带锁调整和优化剩余任务需要指定来源方案。')
        validate_dispatch(body, payload.draft.model_dump(), payload.locks.model_dump() if payload.locks else {})
    parent = get_plan(db, payload.parent_id) if payload.parent_id else None
    # Older clients may omit parent_id. Never let that reset an existing plan's mode.
    if manual and parent is None and latest is not None:
        parent = latest
    if parent and (parent.snapshot_id != snapshot.id or parent.delivery_date != snapshot.delivery_date
                   or parent.group_id != snapshot.group_id):
        raise ApiError(422,'SNAPSHOT_MISMATCH','调整必须使用原方案冻结输入；更新输入请重新规划。')
    # The request already holds the same writer lock as claim().
    expire_queued(db)
    active=db.scalar(select(func.count()).select_from(PlanningJob).where(PlanningJob.status.in_(['QUEUED','RUNNING'])))
    if active>=4: raise ApiError(409,'PLANNING_BUSY','已有4个待完成任务，请稍后重试。')
    if db.scalar(select(PlanningJob.id).where(PlanningJob.delivery_date==snapshot.delivery_date,PlanningJob.group_id==snapshot.group_id,PlanningJob.status.in_(['QUEUED','RUNNING']))):
        raise ApiError(409,'DAY_PLANNING_BUSY','此需求分组已有规划任务，请等待或取消后再开始。')
    s=effective_settings(request.app.state.settings, db)
    strict = payload.route_mode is not None
    root_version = None
    if manual and parent:
        saved = verified_body(parent)
        if (saved.get('snapshot_id') != snapshot.id or saved.get('input_hash') != snapshot.content_hash
                or saved.get('input') != body or body.get('delivery_date') != snapshot.delivery_date
                or body.get('group_id') != snapshot.group_id):
            raise ApiError(422, 'SNAPSHOT_MISMATCH', '来源方案与冻结输入不一致，请重新规划。')
        result = saved['result']
        origin = plan_metadata(db, parent, result)
        s = with_mode(s, origin['route_mode'])
        root_version = origin['root_version']
        strict = (payload.locks is not None or payload.optimize_remaining
                  or result.get('algorithm', {}).get('strict_mode', True))
    elif payload.route_mode is not None:
        s = with_mode(s, payload.route_mode)
    if payload.road_provider is not None and payload.road_provider != s.road_provider:
        raise ApiError(409, 'ROAD_POLICY_CHANGED', '地图服务已切换，请刷新页面后重新提交。')
    if strict:
        require_service(s)
    if payload.refresh_roads and (s.planning_route_mode!='DRIVING' or s.planning_road_source!='LIVE'):
        raise ApiError(422,'ROAD_REFRESH_UNSUPPORTED','当前道路模式不支持强制刷新，请取消刷新选项后按当前道路配置核算。')
    if payload.refresh_roads and not s.road_calls_enabled:
        raise ApiError(422,'LIVE_CALLS_DISABLED','当前入口未开放实时道路刷新，可取消刷新选项后使用已有实路参考。')
    if s.road_calls_enabled and not s.road_web_key:
        raise ApiError(422,'LIVE_KEY_MISSING','当前地图的 Web 服务 Key 尚未配置，请联系管理员。')
    accepted = payload.model_dump()
    accepted.update(route_mode=s.planning_route_mode, road_provider=s.road_provider,
                    strict_mode=strict, root_version=root_version)
    if manual and parent:
        accepted['parent_id'] = parent.id
    accepted['wall_budget_seconds'] = planning_wall_budget_seconds(payload.budget_seconds, payload.wall_budget_seconds)
    job=PlanningJob(delivery_date=snapshot.delivery_date,group_id=snapshot.group_id,snapshot_id=snapshot.id,kind=payload.kind,
                    request=encode(accepted),created_by=identity.account.id,created_by_name=identity.account.display_name)
    db.add(job);db.flush();event(db,identity.account.id,'PLANNING_JOB_CREATED',job.id,f'提交{snapshot.delivery_date}规划任务')
    db.add(admit(job, snapshot, accepted, s))
    view = job_view(db, job)
    db.commit()
    return view


@router.get('/days/{delivery_date}/jobs')
def jobs(delivery_date: date, group_id: str | None = Query(None, max_length=36), active_only: bool = False,
         identity: Identity = Depends(authenticated), db: Session = Depends(database)):
    return recent_jobs(db, delivery_date.isoformat(), group_id, active_only=active_only)


@router.get('/jobs/{job_id}')
def read_job(job_id: str, identity: Identity = Depends(authenticated), db: Session = Depends(database)):
    return job_detail(db, job_id)


@router.get('/jobs/{job_id}/progress')
def read_progress(job_id: str, after: int = Query(0, ge=0, le=9223372036854775807),
                  limit: int = Query(50, ge=1, le=100),
                  identity: Identity = Depends(authenticated), db: Session = Depends(database)):
    return progress_page(db, job_id, after, limit)


@router.post('/jobs/{job_id}/cancel')
def cancel_job(job_id:str,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    job=db.get(PlanningJob,job_id)
    if not job: raise ApiError(404,'JOB_NOT_FOUND','规划任务不存在。')
    if job.status in ['QUEUED','RUNNING']:
        job.cancel_requested=True
        if job.status == 'QUEUED':
            job.status, job.finished_at = 'CANCELLED', now()
            job.error_code, job.error_message = 'CANCELLED', '排队任务已取消，未保存新方案。'
        event(db,identity.account.id,'PLANNING_CANCEL_REQUESTED',job.id,'请求停止规划任务')
    view = job_view(db, job)
    db.commit()
    return view


@router.get('/days/{delivery_date}/plans')
def versions(delivery_date:date,before_version:int|None=Query(None,ge=1,le=2147483647),offset:int=Query(0,ge=0,le=2147483647),limit:int=Query(10,ge=1,le=100),group_id:str|None=Query(None,max_length=36),identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    return version_page(db, delivery_date.isoformat(), group_id, offset, limit, before_version=before_version)


@router.get('/plans/{plan_id}')
def read_plan(plan_id:str,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    return detail(db,get_plan(db,plan_id))


@router.get('/plans/{plan_id}/export.xlsx')
def download_xlsx(plan_id:str,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    plan=detail(db,get_plan(db,plan_id))
    return Response(export_xlsx(plan),media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition':f'attachment; filename="suka-{plan["delivery_date"]}-v{plan["version"]}.xlsx"'})


@router.get('/plans/{plan_id}/export.json')
def download_json(plan_id:str,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    plan=detail(db,get_plan(db,plan_id))
    return Response(encode(plan),media_type='application/json',headers={'Content-Disposition':f'attachment; filename="suka-plan-{plan_id}.json"'})


@router.post('/plans/{plan_id}/confirm',status_code=201)
def confirm(plan_id:str,payload:VersionAction,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    row=get_plan(db,plan_id);latest=expect_head(db,row.delivery_date,payload.expected_head,row.group_id)
    if latest.id!=row.id: raise ApiError(409,'NOT_LATEST_PLAN','请先恢复为新草稿后再确认历史版本。')
    body=verified_body(row);snapshot=db.get(InputSnapshot,row.snapshot_id)
    if not snapshot_input_is_current(db,snapshot,input_context(db,row.delivery_date,group_id=row.group_id)):
        raise ApiError(409,'INPUT_CHANGED','输入已变化，旧版本保留只读，请基于新快照重新规划。')
    proof=check_result(normalize(body['input']),body['result'])
    live=all(s['source']=='LIVE' and s['verified'] for r in body['result']['routes'] for s in r['segments'])
    if not proof['valid'] or not body['result']['confirmable'] or not live:
        raise ApiError(422,'PLAN_NOT_CONFIRMABLE','方案存在冲突、未分配或专车道路未核验，不能确认。',proof['issues'])
    if row.status=='CONFIRMED':return detail(db,row)
    new=append_version(db,snapshot,body['result'],identity.account.id,identity.account.display_name,row,status='CONFIRMED',note=payload.note or '人工确认')
    db.commit();return detail(db,new)


@router.post('/plans/{plan_id}/restore',status_code=201)
def restore(plan_id:str,payload:VersionAction,identity:Identity=Depends(authenticated),db:Session=Depends(database)):
    row=get_plan(db,plan_id);expect_head(db,row.delivery_date,payload.expected_head,row.group_id)
    body=verified_body(row);snapshot=db.get(InputSnapshot,row.snapshot_id)
    new=append_version(db,snapshot,body['result'],identity.account.id,identity.account.display_name,row,note=payload.note or f'从V{row.version}恢复；保留原输入与道路证据')
    db.commit();return detail(db,new)


@router.get('/examples/{fixture_id}')
def example(fixture_id:Literal['MIXED_56','SHARED_40'],identity:Identity=Depends(authenticated)):
    fixture=load_fixture(fixture_id);result=optimize(fixture,FixtureRoad(fixture))
    return {'id':fixture_id,'input':fixture,'result':result,'notice':'固定道路测试；不写入业务资料，不可确认执行。'}


@router.post('/examples/{fixture_id}/recalculate')
def example_manual(fixture_id:Literal['MIXED_56','SHARED_40'],payload:Draft,optimize_routes:bool=False,identity:Identity=Depends(authenticated)):
    fixture=load_fixture(fixture_id);result=allocate_dedicated(fixture,payload.model_dump(),FixtureRoad(fixture),optimize_routes=optimize_routes)
    compare_manual(result,optimize(fixture,FixtureRoad(fixture)))
    return {'id':fixture_id,'input':fixture,'result':result,'notice':'固定道路测试；不写入业务资料，不可确认执行。'}
