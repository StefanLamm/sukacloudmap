"""Durable jobs execute outside request/write transactions; versions are append-only."""
import json
import logging
import math
import threading
import time
from time import time as epoch_now

from sqlalchemy import event as sql_event, func, select, update
from sqlalchemy.orm import defer

from app.api import ApiError, event
from app.database import start_write
from app.map_profiles import effective_settings
from app.planning_execution import check_contract, identity, packet, recover, POLICY
from app.models import PlanningExecution, PlanningProgress, Account, InputSnapshot, PlanningJob, PlanVersion, now
from app.planning_content import content_fields, content_hash, encode
from app.planning_inputs import input_context, snapshot_delivery_modes_current, snapshot_input_is_current
# Retain the service imports used by offline verification and append scripts.
from app.plan_queries import detail, expect_head, head, job_view, meta, verified_body
from app.planning_budget import default_wall_wait_policy, planning_wall_budget_seconds
from app.road_service import DrivingRoad, SyntheticRoad, TruckRoad
from app.auto_dedicated import allocate_dedicated
from app.dispatch_service import allocate_dispatch
from app.plan_modes import plan_metadata, require_service, strict_roads, with_mode
from app.vendor_roads import TRUCK
from app.routing_engine import RoadError, StopSearch, check_result, compare_manual, normalize, optimize, optimize_legacy, optimize_manual, recalculate
from app.route_deep import optimize_deep
from app.source_provenance import collect_source_provenance

log = logging.getLogger('suka.planning')


def append_version(db, snapshot, result, actor_id, actor_name, parent=None, job_id=None, status='DRAFT', note='', *, control=None, job_status=None):
    latest_version = db.scalar(select(func.max(PlanVersion.version)).where(PlanVersion.delivery_date==snapshot.delivery_date)) or 0
    algorithm = result.get('algorithm') or {}
    if job_id and algorithm.get('route_mode') and not algorithm.get('root_version'):
        algorithm['root_version'] = latest_version + 1
    body = {'schema_version': 1, 'input': verified_body(snapshot), 'input_hash': snapshot.content_hash,
            'result': result, 'snapshot_id': snapshot.id}
    row = PlanVersion(delivery_date=snapshot.delivery_date, group_id=snapshot.group_id,version=latest_version+1,
                      parent_id=parent.id if parent else None, snapshot_id=snapshot.id, job_id=job_id, status=status,
                      **content_fields(body), note=note, created_by=actor_id, created_by_name=actor_name)
    if control:
        control()
    db.add(row); db.flush(); event(db, actor_id, 'PLAN_'+status, row.id, f'{snapshot.delivery_date}方案V{row.version}：{note}'[:240])
    from app.plan_summaries import build_summary
    if job_id and job_status is None:
        job_status = db.scalar(select(PlanningJob.status).where(PlanningJob.id == job_id))
    db.add(build_summary(row, result, snapshot.input_fingerprint, job_status))
    db.flush()
    return row


def public_progress(value):
    """Persist only the small, public job-progress contract, not solver objects."""
    if not isinstance(value,dict):return {}
    result={}
    for name,maximum in [('stage',64),('message',240),('best_fee',40)]:
        if isinstance(value.get(name),str):result[name]=value[name][:maximum]
    for name in ('round_index','round_total','seed','candidate_count'):
        number=value.get(name)
        if isinstance(number,int) and not isinstance(number,bool) and number>=0:result[name]=number
    elapsed=value.get('elapsed_seconds')
    if isinstance(elapsed,(int,float)) and not isinstance(elapsed,bool) and math.isfinite(elapsed) and elapsed>=0:
        result['elapsed_seconds']=round(elapsed,3)
    result['updated_at']=now()
    return result


def _same_driving_service(request, expected):
    return (isinstance(request, dict) and request.get('source') == 'DRIVING'
            and request.get('endpoint') == expected['endpoint']
            and type(request.get('strategy')) is type(expected['strategy'])
            and request.get('strategy') == expected['strategy'])


def verify_deep_result(body,result,road,was_cancelled=False,*,control=None):
    """A second publication gate, separate from the search and road collector."""
    if control:
        control()
    data=normalize(body);proof=check_result(data,result,control)
    truck_reference = getattr(road, 'truck_reference_only', False)
    allowed = {'ROAD_NOT_VERIFIED', 'ROAD_TIME_UNVERIFIED'} if truck_reference else {'DRIVING_REFERENCE'}
    if not result.get('fees_complete') or result.get('unassigned') or any(i['code'] not in allowed for i in proof['issues']):
        raise ApiError(422,'DEEP_NO_FEASIBLE_PLAN','尚未找到覆盖全部门店且通过费用与配送限制校验的方案，请核对资料后重试。',proof['issues'])
    if result.get('check')!=proof:
        raise ApiError(422,'DEEP_RESULT_INTEGRITY','深度规划结果复核不一致，未保存新方案。')
    validation=result.get('algorithm',{}).get('final_validation',{})
    if not result['routes']:
        if validation.get('mode')!='COMMON_ONLY_VALIDATED' or validation.get('fresh') is not False or validation.get('selected_segments')!=0:
            raise ApiError(422,'DEEP_ROAD_RECEIPT','全共配方案不能标记为专车道路实时复核。')
        return
    if truck_reference and (result.get('confirmable') is not False or result.get('road_source') != 'UNVERIFIED'
            or validation.get('mode') != 'TRUCK_REFERENCE' or validation.get('fresh') is not True
            or validation.get('selected_segments') != sum(len(r['segments']) for r in result['routes'])):
        raise ApiError(422, 'TRUCK_REFERENCE_SCOPE', '货车路线尚未核验计划发车时间和限行，不能作为已核验方案。')
    if not isinstance(road,DrivingRoad):return
    if result.get('road_source')!='DRIVING' or result.get('confirmable') is not False:
        raise ApiError(422,'DEEP_DRIVING_SCOPE','普通驾车参考不能标记为已核验货车执行方案。')
    live=road.call_limit!=0 and road.settings.road_calls_enabled
    claims_fresh=validation.get('fresh') is True or validation.get('mode')=='FRESH_DRIVING_VALIDATED'
    if not live and claims_fresh:
        raise ApiError(422,'DEEP_ROAD_RECEIPT','当前入口未开放实时算路，结果不能标记为本轮实时复核。')
    if (was_cancelled or not live) and not claims_fresh:
        for route in result['routes']:
            for segment in route['segments']:
                if control:
                    control()
                if not road.valid_reference(segment,allow_expired=True,allow_historical_status=True) or not 0<=int(time.time())-segment['received_at']<7*86400:
                    raise ApiError(422,'DEEP_ROAD_REFERENCE_EXPIRED','参考道路已过期或证据无效，未保存新方案。')
                request = segment['request']
                expected = road.provider_request(request['origin'], request['destination'])
                if not _same_driving_service(request, expected):
                    raise ApiError(422, 'DEEP_ROAD_RECEIPT', '参考道路与当前地图服务不一致，未保存新方案。')
        return
    if validation.get('mode')!='FRESH_DRIVING_VALIDATED' or validation.get('fresh') is not True:
        raise ApiError(422,'DEEP_ROAD_VERIFICATION_REQUIRED','专车道路尚未完成本轮道路复核，未保存新方案。')
    started,finished=validation.get('network_started_at'),validation.get('network_finished_at')
    if any(isinstance(n,bool) or not isinstance(n,(int,float)) or not math.isfinite(n) for n in (started,finished)) or not 0<started<=finished<=time.time()+1:
        raise ApiError(422,'DEEP_ROAD_RECEIPT','道路复核时间记录无效，未保存新方案。')
    selected={}
    for route in result['routes']:
        origin=data['warehouses'][data['vehicles'][route['vehicle_id']]['warehouse_id']]
        for task_id,segment in zip(route['task_ids'],route['segments']):
            if control:
                control()
            target=data['tasks'][task_id]
            expected = road.provider_request(origin, target)
            key = content_hash(expected)
            metadata=segment.get('actual_source_receipt')
            if not isinstance(metadata,dict):raise ApiError(422,'DEEP_ROAD_RECEIPT','缺少本轮道路真实回执，未保存新方案。')
            receipt={**metadata,'polyline':segment['polyline']}
            request=receipt.get('request',{})
            if not _same_driving_service(request, expected) or not _same_driving_service(segment.get('request'), expected):
                raise ApiError(422, 'DEEP_ROAD_RECEIPT', '道路回执与当前地图服务不一致，未保存新方案。')
            try:canonical=content_hash(road.provider_request(request.get('origin',{}),request.get('destination',{})))
            except (KeyError,TypeError,ValueError,RoadError):
                raise ApiError(422,'DEEP_ROAD_RECEIPT','道路实际回执的坐标记录无效，未保存新方案。') from None
            if (canonical != key or not road.valid_reference(receipt, allow_expired=getattr(road, 'fresh_only', False))
                or not started<=receipt['received_at']<=finished
                or segment.get('time_status')!='CURRENT_TRAFFIC_REFERENCE'
                or segment.get('provider_evidence_hash')!=receipt['evidence_hash']
                or segment['received_at']!=receipt['received_at']
                or segment['meters']!=receipt['meters'] or segment['seconds']!=receipt['seconds']):
                raise ApiError(422,'DEEP_ROAD_RECEIPT','选中道路与本轮实际回执不一致，未保存新方案。')
            selected[key]={k:receipt[k] for k in ('received_at','meters','seconds','evidence_hash')}
            origin=target
    counters=(validation.get('actual_calls'),validation.get('total_job_calls'),validation.get('source_count'))
    if any(type(n) is not int or n < 0 for n in counters):
        raise ApiError(422,'DEEP_ROAD_RECEIPT','道路采集数量无效，未保存新方案。')
    batch_mode = getattr(road, 'fresh_only', False)
    reused = validation.get('reused_job_directions', 0) if batch_mode else 0
    if batch_mode and (validation.get('measurement_policy') != 'CURRENT_JOB_PROVIDER_ONLY'
            or started != road.batch_started_at
            or type(reused) is not int or not 0 <= reused <= validation.get('source_count', -1)):
        raise ApiError(422,'DEEP_ROAD_RECEIPT','本轮道路采集批次记录不一致，未保存新方案。')
    verified_directions = validation.get('actual_calls',0) + reused
    if (validation.get('total_job_calls')!=road.stats().get('calls')
        or validation.get('actual_calls',0)>validation.get('total_job_calls',0)
        or validation.get('source_count',0)>verified_directions
        or validation.get('source_count',0)<len(selected)
        or validation.get('selected_provider_sources')!=selected or validation.get('selected_provider_count')!=len(selected)
        or validation.get('selected_segments')!=sum(len(row['segments']) for row in result['routes'])
        or validation.get('selected_subset_of_collected') is not True
        or not isinstance(validation.get('actual_calls'),int) or isinstance(validation.get('actual_calls'),bool)
        or verified_directions<len(selected)):
        raise ApiError(422,'DEEP_ROAD_RECEIPT','道路采集数量与最终选择不一致，未保存新方案。')
    if batch_mode:
        for key, metadata in selected.items():
            if control:
                control()
            receipt = road.batch_receipt(key)
            if receipt is None or any(receipt.get(k)!=v for k,v in metadata.items()):
                raise ApiError(422,'DEEP_ROAD_RECEIPT','选中道路不属于本轮实时采集批次，未保存新方案。')


def _verify_current_job_roads(result, road, control=None):
    """Check that priced manual and truck routes use only measurements made by this job."""
    if not getattr(road, 'fresh_only', False):
        return
    for route in result['routes']:
        for segment in route['segments']:
            if control:
                control()
            request = segment['request']
            if isinstance(road, DrivingRoad):
                expected = road.provider_request(request['origin'], request['destination'])
                measured = road.batch_receipt(content_hash(expected))
                if (measured is None or not _same_driving_service(request, expected)
                        or not _same_driving_service(measured.get('request'), expected)
                        or segment.get('source') != 'DRIVING' or segment.get('verified') is not False):
                    raise ApiError(422, 'CURRENT_ROAD_REQUIRED', '本轮道路与当前地图服务不一致，未保存新方案。')
            else:
                measured = road.local.get(content_hash(request))
                endpoint, policy = TRUCK[road.provider]
                if (request.get('source') != 'LIVE' or request.get('endpoint') != endpoint
                        or request.get('strategy') != policy or segment.get('source') != 'LIVE'
                        or measured is None or measured.get('evidence_hash') != segment.get('evidence_hash')
                        or measured.get('verified') != segment.get('verified')):
                    raise ApiError(422, 'CURRENT_ROAD_REQUIRED', '货车道路与本轮地图服务回执不一致，未保存新方案。')
            if (measured is None or measured.get('received_at', 0) < road.batch_started_at
                    or any(segment.get(k) != measured.get(k) for k in ('meters','seconds','received_at','polyline'))):
                raise ApiError(422,'CURRENT_ROAD_REQUIRED','参与核算的道路不属于本轮地图服务回执，未保存新方案。')


class Lease(str):
    """A claim carries its immutable fencing token into all worker callbacks."""
    def __new__(cls, job_id, generation):
        value = str.__new__(cls, job_id)
        value.generation = generation
        return value


class PlanningRunner:
    def __init__(self, engine, sessions, settings):
        self.engine, self.sessions, self.settings = engine, sessions, settings
        self.stop_event = threading.Event()
        self.thread = self.process = None
        self._claim = None
        self.claim_reporter = None

    def start(self):
        if not self.settings.planning_max_concurrent_jobs:
            return
        if self.thread and self.thread.is_alive():
            return
        self.stop_event.clear()
        from app.planning_process import supervise
        target = (lambda: supervise(self)) if self.settings.planning_worker_process else self.loop
        self.thread = threading.Thread(target=target, name='suka-planning', daemon=True)
        self.thread.start()

    def close(self):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout=15)

    def loop(self):
        while not self.stop_event.is_set():
            try:
                if self.has_pending():
                    from app.route_parallel import coordinator
                    with coordinator() as available:
                        if available and (job_id := self.claim()):
                            self.run(job_id)
                            if self.claim_reporter is not None and not self.stop_event.is_set():
                                self.claim_reporter(None)
                            continue
                self.stop_event.wait(.25)
            except Exception as exc:
                log.error('planning_worker_error exception_type=%s', type(exc).__name__)
                self.stop_event.wait(.5)

    @staticmethod
    def _expired(instant):
        return (PlanningJob.status == 'RUNNING') & (
            PlanningJob.lease_until.is_(None) | (PlanningJob.lease_until < instant))

    def _lease(self, job_id):
        if isinstance(job_id, Lease):
            return job_id
        return self._claim if self._claim == job_id else Lease(job_id, 0)

    @staticmethod
    def _runnable(job_id, instant):
        generation = select(PlanningExecution.generation).where(
            PlanningExecution.job_id == job_id).scalar_subquery()
        return ((PlanningJob.id == job_id) & (PlanningJob.status == 'RUNNING')
                & PlanningJob.cancel_requested.is_(False) & (PlanningJob.lease_until >= instant)
                & (func.coalesce(generation, 0) == job_id.generation))

    def _pending(self, instant):
        return (PlanningJob.status == 'QUEUED') | self._expired(instant)

    def _capacity(self, db, instant):
        active = db.scalar(select(func.count()).select_from(PlanningJob).where(
            PlanningJob.status == 'RUNNING', PlanningJob.lease_until >= instant))
        return active < self.settings.planning_max_concurrent_jobs

    def has_pending(self):
        with self.sessions() as db:
            instant = now()
            return (db.scalar(select(PlanningJob.id).where(self._pending(instant)).limit(1))
                    is not None and self._capacity(db, instant))

    def claim(self):
        with self.sessions() as db:
            start_write(db, self.engine)
            instant = now()
            # Serialize the capacity check with claim across all ASGI instances.
            if not self._capacity(db, instant):
                return None
            job = db.scalar(select(PlanningJob).options(defer(PlanningJob.request), defer(PlanningJob.result))
                            .where(self._pending(instant)).order_by(PlanningJob.created_at, PlanningJob.id).limit(1))
            if job is None:
                return None
            state = db.get(PlanningExecution, job.id, options=[defer(PlanningExecution.checkpoint)])
            if job.cancel_requested:
                job.status, job.finished_at = 'CANCELLED', instant
                db.commit()
                return None
            if job.status == 'RUNNING':
                if state is None or job.kind == 'MANUAL' or job.lease_until is None:
                    # No safe checkpoint contract for legacy jobs or unfinished manual drafts.
                    job.status, job.finished_at = 'FAILED', instant
                    job.error_code, job.error_message = 'WORKER_INTERRUPTED', '服务中断，原输入保留，请重新规划。'
                    db.commit()
                    return None
                if state.metered_at is not None:
                    # The last unreported interval may have been all CPU. Never
                    # give it back after a crash, nor charge post-lease downtime.
                    delta = max(0., min(epoch_now(), job.lease_until + 1) - state.metered_at)
                    state.used_seconds = min(state.compute_seconds, state.used_seconds + delta)
                state.recovery = 'RECLAIMED'
            if state:
                state.generation += 1
                state.metered_at = epoch_now()
            job.status, job.lease_until = 'RUNNING', instant + 60
            job.started_at = job.started_at or instant
            db.commit()
            self._claim = Lease(job.id, state.generation if state else 0)
            if self.claim_reporter is not None:
                self.claim_reporter((job.id, self._claim.generation, state.deadline if state else None))
            return self._claim

    def _update_running(self, job_id, *, progress=None, checkpoint=None, meter=None):
        job_id = self._lease(job_id)
        with self.sessions() as db:
            start_write(db, self.engine)
            instant = now()
            state = db.get(PlanningExecution, job_id, options=[defer(PlanningExecution.checkpoint)])
            if state and (state.generation != job_id.generation or epoch_now() >= state.deadline):
                return False
            values = {'lease_until': instant + 60} if progress is None else {'result': progress}
            changed = db.execute(update(PlanningJob).where(
                self._runnable(job_id, instant)).values(**values)).rowcount
            if changed != 1:
                return False
            if progress is not None:
                db.add(PlanningProgress(job_id=str(job_id), payload=progress))
            if state:
                if checkpoint is not None:
                    state.checkpoint = checkpoint
                if meter:
                    meter(state)
            db.commit()
            return True

    def renew_lease(self, job_id):
        return self._update_running(job_id)

    def run(self, job_id):
        job_id = self._lease(job_id)
        execution = search_started = search_finished = None
        recovery = None
        previous_used = 0.
        def usage():
            if search_started is None:
                return previous_used
            elapsed = (search_finished or time.monotonic()) - search_started
            return previous_used + max(0., elapsed - float(getattr(road, 'io_seconds', 0)))

        def meter(state):
            state.metered_at = epoch_now()
            state.used_seconds = max(state.used_seconds, usage())
            state.recovery = recovery

        def owns(db, current):
            if current is None or current.status != 'RUNNING':
                return False
            state = db.get(PlanningExecution, job_id, options=[defer(PlanningExecution.checkpoint)])
            if (state.generation if state else 0) != job_id.generation:
                return False
            if current.kind == 'OPTIMIZE' and (current.lease_until or 0) < now():
                return False
            if state:
                meter(state)
            return True

        job_started=time.monotonic()
        job_epoch_started=epoch_now()
        wall_state=None
        result=None
        result_verified=False
        def wait_audit(instant=None):
            if wall_state is None:return {}
            instant=time.monotonic() if instant is None else instant
            elapsed=max(0.,instant-job_started)
            total=wall_state['queue_wait_seconds']+elapsed
            return {'lease_generation':job_id.generation, 'budget_policy':POLICY,
                    'recovery':recovery, 'compute_used_seconds':round(usage(), 6),
                    'compute_previous_seconds':round(previous_used, 6),
                    'queue_wait_seconds':round(wall_state['queue_wait_seconds'],6),
                    'requested_compute_budget_seconds':wall_state['compute_budget_seconds'],
                    'job_elapsed_seconds':round(elapsed,6),
                    'total_wait_elapsed_seconds':round(total,6),
                    'deadline_overrun_seconds':round(max(0.,total-wall_state['wall_budget_seconds']),6),
                    'job_wall_budget_seconds':wall_state['wall_budget_seconds'],
                    'job_wall_deadline':wall_state['deadline'],
                    'job_wall_deadline_epoch':wall_state['deadline_epoch'],
                    'queue_clock_policy':'CREATED_AT_SECONDS_FLOOR_PLUS_WORKER_MONOTONIC; CONSERVATIVE_PRECISION'}
        def wall_publication_gate(current, checked_result):
            instant=time.monotonic()
            checked_result.setdefault('algorithm',{}).update(wait_audit(instant))
            if instant<wall_state['deadline'] and epoch_now()<wall_state['deadline_epoch']:return False
            checked_result['algorithm'].update(stop_reason='WALL_BUDGET',publication='NOT_PUBLISHED_WALL_DEADLINE')
            current.result=encode(checked_result);current.status='FAILED';current.error_code='WALL_BUDGET'
            current.error_message='总等待截止（含排队），已校验结果保留在任务中，未新增业务方案。'
            current.finished_at=now()
            return True
        heartbeat_stop=threading.Event();lost_lease=threading.Event();heartbeat_thread=None
        def heartbeat():
            while not heartbeat_stop.wait(10):
                try:
                    if not self._update_running(job_id, meter=meter):lost_lease.set();return
                except Exception as exc:
                    log.error('planning_heartbeat_error exception_type=%s',type(exc).__name__)
        road=None
        try:
            with self.sessions() as db:
                job = db.get(PlanningJob, job_id, options=[defer(PlanningJob.result)])
                if job is None or job.status != 'RUNNING':return
                execution = db.get(PlanningExecution, job_id)
                if (execution.generation if execution else 0) != job_id.generation:
                    return
                if (job.lease_until or 0) < now():
                    return
                payload = json.loads(job.request)
                # Acceptance, queue, preparation, search and verification share
                # one wall allowance. created_at is a seconds-floor timestamp;
                # using that lower bound can shorten, never extend, its cutoff.
                compute_budget=payload['budget_seconds']
                wall_budget=planning_wall_budget_seconds(compute_budget,payload.get('wall_budget_seconds'))
                if execution:
                    wall_budget, compute_budget = execution.wall_seconds, execution.compute_seconds
                    previous_used = execution.used_seconds
                if isinstance(wall_budget,bool) or not math.isfinite(float(wall_budget)) or wall_budget<=0:
                    raise ApiError(422,'WALL_BUDGET_INVALID','任务总等待时限无效，请重新提交规划。')
                accepted_epoch=float(job.created_at)
                if execution:
                    accepted_epoch=min(accepted_epoch, execution.deadline - wall_budget)
                queue_wait=max(0.,job_epoch_started-accepted_epoch)
                wall_deadline=job_started+max(0.,wall_budget-queue_wait)
                wall_state={'queue_wait_seconds':queue_wait,'wall_budget_seconds':wall_budget,
                            'compute_budget_seconds':compute_budget,
                            'deadline':wall_deadline,'deadline_epoch':accepted_epoch+wall_budget}
                if time.monotonic()>=wall_deadline or epoch_now()>=wall_state['deadline_epoch']:raise StopSearch('WALL_BUDGET')
                if previous_used >= compute_budget:
                    raise ApiError(409, 'TIME_BUDGET', '原计算预算已用尽，未新增方案。')
                if not db.scalar(select(Account.id).where(Account.id == job.created_by,
                                 Account.active.is_(True), Account.deleted_at.is_(None))):
                    raise ApiError(409, 'ACCOUNT_DISABLED', '发起账号已停用，未启动计算。')
                snapshot = db.get(InputSnapshot, job.snapshot_id); body = verified_body(snapshot)
                # Each worker can live across many profile changes. Resolve once
                # per attempt so an in-flight route never mixes provider keys.
                job_settings = effective_settings(self.settings, db)
                admitted_mode = payload.get('route_mode')
                if admitted_mode is None and execution:
                    admitted_mode = json.loads(execution.identity_json).get('mode')
                if admitted_mode is not None:
                    job_settings = with_mode(job_settings, admitted_mode)
                strict = payload.get('strict_mode', False)
                if strict and payload.get('road_provider') == job_settings.road_provider:
                    require_service(job_settings)
                if execution:
                    producer = identity(job, snapshot, payload, job_settings)
                    recovery = check_contract(execution, producer)
                elif payload.get('road_provider', 'AMAP') != job_settings.road_provider:
                    raise ApiError(409, 'ROAD_POLICY_CHANGED', '地图服务已切换，请重新提交规划任务。')
                if job_settings.road_calls_enabled and not job_settings.road_web_key:
                    raise ApiError(422, 'LIVE_KEY_MISSING', '当前地图的 Web 服务 Key 尚未配置，请联系管理员。')
                parent_result = incumbent_result = None
                if job.kind == 'OPTIMIZE':
                    if not snapshot_input_is_current(db, snapshot, input_context(
                            db, job.delivery_date, group_id=job.group_id), body=body):
                        raise ApiError(409, 'INPUT_CHANGED', '规划输入已改变，请重新冻结输入。')
                    expect_head(db, job.delivery_date, payload['expected_head'], job.group_id)
                    from app.plan_history import load_history
                    history = load_history(db, job, snapshot, body)
                    incumbent_result = history.latest_result
                elif payload.get('parent_id'):
                    parent = db.get(PlanVersion, payload['parent_id'])
                    if (not parent or parent.snapshot_id != snapshot.id or parent.delivery_date != job.delivery_date
                            or parent.group_id != job.group_id):
                        raise ApiError(422, 'SNAPSHOT_MISMATCH', '来源方案与当前规划任务不一致，请重新选择方案。')
                    saved = verified_body(parent)
                    if (saved.get('snapshot_id') != snapshot.id or saved.get('input_hash') != snapshot.content_hash
                            or saved.get('input') != body or body.get('delivery_date') != snapshot.delivery_date
                            or body.get('group_id') != snapshot.group_id):
                        raise ApiError(422, 'SNAPSHOT_MISMATCH', '来源方案与冻结输入不一致，请重新规划。')
                    parent_result = saved['result']
                    origin = plan_metadata(db, parent, parent_result)
                    if payload.get('route_mode') and (origin['route_mode'] != job_settings.planning_route_mode
                            or origin['root_version'] != payload.get('root_version')):
                        raise ApiError(409, 'ROAD_POLICY_CHANGED', '来源总规划与人工任务的路径方式不一致，请重新提交。')
            heartbeat_thread=threading.Thread(target=heartbeat,name='suka-planning-heartbeat',daemon=True);heartbeat_thread.start()
            last_poll = [0, False]
            def cancelled():
                if self.stop_event.is_set() or lost_lease.is_set(): return True
                if time.monotonic()-last_poll[0] >= .2:
                    with self.sessions() as db:
                        active = db.scalar(select(PlanningJob.id).where(self._runnable(job_id, now())))
                        last_poll[:] = [time.monotonic(), active is None]
                return last_poll[1]
            def publication_deadline():
                if time.monotonic()>=wall_deadline or epoch_now()>=wall_state['deadline_epoch']:raise StopSearch('WALL_BUDGET')
            def wall_control():
                if getattr(road, 'service_error', None):
                    raise road.service_error
                publication_deadline()
                if cancelled():raise StopSearch('CANCELLED')
            last_progress=[0,None]
            def progress(value):
                state=public_progress(value)
                if 'stage' not in state:return
                instant=time.monotonic()
                if state['stage']==last_progress[1] and instant-last_progress[0]<1:return
                try:
                    if self._update_running(job_id, progress=encode({'_progress': state}), meter=meter):
                        last_progress[:] = [instant, state['stage']]
                except Exception as exc:
                    # A transient progress-write conflict must not discard a
                    # valid optimization incumbent. The lease/cancel gates
                    # remain authoritative before any final publication.
                    log.warning('planning_progress_error exception_type=%s',type(exc).__name__)
            adapter = DrivingRoad if job_settings.planning_route_mode == 'DRIVING' else TruckRoad
            wall_control()
            road = SyntheticRoad(normalize(body)) if job_settings.planning_road_source == 'TEST_GRID' else adapter(
                job_settings,cancelled=cancelled,fresh_only=True,
                production_planning=True,wall_deadline=wall_deadline,network_control=wall_control)
            if strict:
                strict_roads(road)
            truck_reference = strict and job_settings.planning_route_mode == 'TRUCK' and job_settings.planning_road_source == 'LIVE'
            road.adaptive_budget = self.settings.planning_adaptive_budget
            preparation_seconds=time.monotonic()-job_started
            search_started = time.monotonic()
            wall_control()
            if job.kind == 'OPTIMIZE':
                road.plan_history = history
                road.resume_result = None
                available = compute_budget - previous_used
                if execution and execution.generation > 1:
                    def replay_guard():
                        wall_control()
                        if usage() >= compute_budget:
                            raise StopSearch('TIME_BUDGET')
                    road.resume_result, recovery = recover(
                        execution, job, road, body, replay_guard, producer, recovery)
                    replay_guard()
                    available = compute_budget - usage()
                if execution:
                    def save_incumbent(incumbent):
                        wall_control()
                        try:
                            self._update_running(job_id, checkpoint=packet(execution, incumbent, producer), meter=meter)
                        except Exception as exc:
                            log.warning('planning_checkpoint_error exception_type=%s', type(exc).__name__)
                    road.save_incumbent = save_incumbent
                deep_options = dict(initial_result=incumbent_result, progress=progress,
                                    wall_budget_seconds=max(0.,wall_deadline-time.monotonic()))
                test_experiments = getattr(self.settings, 'planning_deep_experiments', None)
                if test_experiments is not None:
                    if self.settings.environment != 'test':
                        raise ApiError(409,'TEST_EXPERIMENTS_FORBIDDEN','规划实验开关仅允许隔离 test 环境。')
                    deep_options['experiments'] = dict(test_experiments)
                    deep_options['deadline_limited_candidates'] = True
                search_start_wait = wait_audit()['total_wait_elapsed_seconds']
                from app.planning_trace import job_trace
                with job_trace(job_settings, job_id, execution.generation if execution else 0, body, road):
                    if truck_reference:
                        road.truck_reference_only = True
                        progress({'stage': 'SEARCH', 'message': '使用货车接口计算参考线路，计划发车时间和限行尚未核验'})
                        result = optimize_legacy(body, road, available, payload['seed'], cancelled)
                        count = sum(len(r['segments']) for r in result['routes'])
                        result['algorithm']['final_validation'] = dict(
                            mode='TRUCK_REFERENCE' if count else 'COMMON_ONLY_VALIDATED',
                            fresh=bool(count), selected_segments=count, actual_calls=road.calls)
                    else:
                        result = optimize_deep(body, road, available, payload['seed'], cancelled,
                                               **deep_options)
                search_finished = time.monotonic()
                algorithm = result.get('algorithm', {})
                first = algorithm.get('diagnostics', {}).get('first_complete_elapsed_seconds')
                if first is not None:
                    algorithm['first_complete_total_wait_seconds'] = round(search_start_wait + first, 6)
                if test_experiments is not None:
                    result.setdefault('algorithm', {})['test_experiments_override'] = dict(test_experiments)
                if incumbent_result:compare_manual(result,incumbent_result)
            else:
                started = time.monotonic()
                started_io=float(getattr(road,'io_seconds',0))
                def control():
                    wall_control()
                    elapsed=time.monotonic()-started
                    if elapsed-max(0,float(getattr(road,'io_seconds',0))-started_io)>payload['budget_seconds']:raise StopSearch('TIME_BUDGET')
                try:
                    if payload.get('locks') is not None or payload.get('optimize_remaining'):
                        result = allocate_dispatch(body, payload['draft'], road, control,
                                                   optimize_routes=payload.get('optimize_routes', False),
                                                   optimize_remaining=payload.get('optimize_remaining', False),
                                                   locks=payload.get('locks'))
                    else:
                        result = allocate_dedicated(body,payload['draft'],road,control,optimize_routes=payload.get('optimize_routes',False))
                except StopSearch as exc:
                    raise ApiError(409,exc.reason,'重算已停止，人工选择已保留在浏览器，尚未保存新版本。')
                search_finished = time.monotonic()
                result['algorithm']['road_stats'] = road.stats()
                if parent_result: compare_manual(result,parent_result)
            if getattr(road, 'service_error', None):
                raise road.service_error
            if truck_reference and result['routes']:
                result.update(confirmable=False, execution_scope='REFERENCE_ONLY')
            if self.settings.planning_road_source == 'TEST_GRID':
                result['confirmable']=False;result['road_source']='FIXTURE';result['execution_scope']='TEST_ONLY'
            _verify_current_job_roads(result, road, publication_deadline)
            if job.kind == 'OPTIMIZE':
                if (isinstance(road, DrivingRoad) and road.fresh_only and road.calls
                        and not road.stats()['job_measured_directions']
                        and not (strict and road.no_path_count and not road.failures)):
                    code = 'CURRENT_AMAP_UNAVAILABLE' if job_settings.road_provider == 'AMAP' else 'CURRENT_ROAD_UNAVAILABLE'
                    raise ApiError(502, code, '本轮地图服务未返回可用道路，未生成替代方案，请稍后重试。')
                verify_deep_result(body,result,road,cancelled(),control=publication_deadline)
                history.finish(result, wait_audit()['total_wait_elapsed_seconds'])
                result_verified=True
                progress({'stage':'SAVING','message':'校验完成，正在保存最低费用可行方案','best_fee':result['total_fee']})
            result.setdefault('algorithm',{}).update(
                source_provenance=collect_source_provenance(),
                road_provider=job_settings.road_provider, route_mode=job_settings.planning_route_mode,
                root_version=payload.get('root_version'), strict_mode=strict,
                requested_compute_budget_seconds=compute_budget,
                job_wall_budget_seconds=wall_budget,
                job_wall_deadline=wall_deadline,
                worker_preparation_seconds=round(preparation_seconds,6),
                total_call_policy='PRODUCTION_UNLIMITED' if self.settings.planning_road_source!='TEST_GRID' else 'ISOLATED_FIXTURE')
            with self.sessions() as db:
                start_write(db, self.engine)
                current = db.get(PlanningJob, job_id, options=[defer(PlanningJob.request), defer(PlanningJob.result)])
                if not owns(db, current) or self.stop_event.is_set():return
                if wall_publication_gate(current,result):db.commit();return
                if current.lease_until is None or current.lease_until < now():
                    current.status='FAILED';current.error_code='WORKER_INTERRUPTED';current.error_message='任务租约已过期，原输入保留，请重新规划。';current.finished_at=now();db.commit();return
                stopped = result.get('algorithm', {}).get('stop_reason') == 'CANCELLED' or current.cancel_requested
                if current.kind == 'MANUAL' and stopped:
                    # Manual recalculation can return an incomplete draft. A late
                    # cancellation must not publish it or replace the user's edits.
                    current.status = 'CANCELLED'
                    current.error_code = 'CANCELLED'
                    current.error_message = '人工重算已取消，未保存新方案。'
                    current.result = encode({'algorithm': wait_audit()})
                    current.finished_at = now()
                    db.commit()
                    return
                snapshot=db.get(InputSnapshot,current.snapshot_id)
                latest=head(db,current.delivery_date,current.group_id,include_content=False)
                actor = db.scalar(select(Account.id).where(
                    Account.id == current.created_by, Account.active.is_(True), Account.deleted_at.is_(None)))
                if actor is None:
                    current.status='FAILED';current.error_code='ACCOUNT_DISABLED';current.error_message='发起账号已停用，计算结果保留在任务中，未新增方案。'
                elif current.kind=='OPTIMIZE' and not snapshot_input_is_current(
                        db,snapshot,input_context(db,current.delivery_date,group_id=current.group_id)):
                    current.status='CANCELLED' if current.cancel_requested else 'FAILED';current.error_code='INPUT_CHANGED';current.error_message='计算期间需求或基础资料已变化，结果保留在任务中；请冻结最新输入后重新规划。'
                elif current.kind == 'MANUAL' and not snapshot_delivery_modes_current(db, body):
                    current.status = 'CANCELLED' if current.cancel_requested else 'FAILED'
                    current.error_code = 'INPUT_CHANGED'
                    current.error_message = '核算期间门店配送方式已变化，未保存新方案。请重新冻结输入后规划。'
                elif (latest.version if latest else 0) != payload['expected_head']:
                    current.status='FAILED';current.error_code='PLAN_VERSION_CONFLICT';current.error_message='重算期间已有新方案，结果保留，请刷新后重新操作。'
                else:
                    parent = (db.get(PlanVersion, payload['parent_id'], options=[defer(PlanVersion.content)])
                              if payload.get('parent_id') else latest)
                    if wall_publication_gate(current,result):db.commit();return
                    result['algorithm']['cancelled_verified_retained'] = bool(stopped and result_verified)
                    append_version(db,snapshot,result,current.created_by,current.created_by_name,parent,current.id,
                                   note=payload.get('note') or ('取消前保留的完整结果' if stopped else '自动规划' if current.kind=='OPTIMIZE' else '人工调整重算'),
                                   job_status='CANCELLED' if stopped else 'COMPLETED', control=publication_deadline)
                    current.result=encode(result)
                    publication_deadline()
                    current.status='CANCELLED' if stopped else 'COMPLETED'
                    current.finished_at=now()
                    db.flush()
                    publication_deadline()
                    @sql_event.listens_for(db, 'before_commit', once=True)
                    def final_gate(_session):
                        publication_deadline()
                        if current.lease_until < now():
                            raise ApiError(409, 'WORKER_INTERRUPTED', '任务租约已过期，原输入保留，请重新规划。')
                    db.commit()
                    return
                current.result = encode(result)
                current.finished_at=now()
                db.commit()
        except Exception as exc:
            if getattr(road, 'service_error', None):
                exc = road.service_error
            if isinstance(exc,StopSearch):
                exc=ApiError(409,exc.reason,'总等待截止（含排队），原输入保留，未新增业务方案。'
                             if exc.reason=='WALL_BUDGET' else '任务已停止，原输入保留，尚未保存新方案。')
            elif isinstance(exc,RoadError) and exc.code in {'CANCELLED','WALL_BUDGET','LIVE_CALLS_DISABLED'}:
                exc=ApiError(409,exc.code,exc.message)
            with self.sessions() as db:
                start_write(db,self.engine); job=db.get(PlanningJob,job_id,options=[defer(PlanningJob.request)])
                if not owns(db, job) or self.stop_event.is_set():return
                if wall_state is not None:
                    saved=result if result_verified and isinstance(exc,ApiError) and exc.code=='WALL_BUDGET' else None
                    if saved is None:
                        try:saved=json.loads(job.result) if job.result else {}
                        except (TypeError,ValueError):saved={}
                    if not isinstance(saved,dict):saved={}
                    saved.setdefault('algorithm',{}).update(wait_audit())
                    if isinstance(exc,ApiError) and exc.code=='WALL_BUDGET':
                        saved['algorithm'].update(stop_reason='WALL_BUDGET',publication='NOT_PUBLISHED_WALL_DEADLINE')
                    job.result=encode(saved)
                job.status='CANCELLED' if isinstance(exc,ApiError) and exc.code=='CANCELLED' else 'FAILED'
                job.error_code=exc.code if isinstance(exc,ApiError) else 'PLANNING_FAILED'
                job.error_message=exc.message if isinstance(exc,ApiError) else '规划未完成，已保存输入，请检查配置后重试。'
                job.finished_at=now(); db.commit()
            if not isinstance(exc,ApiError): log.error('planning_failed job_id=%s exception_type=%s',job_id,type(exc).__name__)

        finally:
            heartbeat_stop.set()
            if heartbeat_thread:heartbeat_thread.join(timeout=1)
            if road is not None and callable(getattr(road,'close',None)):road.close()
