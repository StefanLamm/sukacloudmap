"""Frozen admission contract and fee-free checkpoints, scoped to one business DB."""
import json
import time

from sqlalchemy import select, update

from app.api import ApiError
from app.models import PlanningExecution, PlanningJob
from app.planning_budget import planning_wall_budget_seconds
from app.planning_content import content_hash, encode
from app.route_verification import complete, recipe, replay
from app.routing_engine import normalize, RoadError, StopSearch
from app.source_provenance import app_source_inventory

POLICY = 'ACCEPTANCE_V2'
RULES = 'FROZEN_DELIVERY_MODES_V1'


def identity(job, snapshot, payload, settings):
    return dict(input_hash=snapshot.content_hash, input_fingerprint=snapshot.input_fingerprint,
                request_hash=content_hash(payload), seed=payload['seed'], actor=job.created_by,
                source=settings.planning_road_source, mode=settings.planning_route_mode,
                road_provider=settings.road_provider,
                live=settings.road_calls_enabled, rules=RULES, policy=POLICY,
                algorithm=app_source_inventory()['app_source_hash'],
                switches=content_hash([settings.planning_deep_experiments, settings.planning_adaptive_budget,
                                       settings.planning_parallel_search, settings.planning_joint_reoptimization,
                                       settings.planning_dynamic_edge_priority, settings.planning_parallel_workers]))


def admit(job, snapshot, payload, settings):
    compute = payload['budget_seconds']
    wall = planning_wall_budget_seconds(compute, payload.get('wall_budget_seconds'))
    return PlanningExecution(job_id=job.id, deadline=job.created_at + wall, wall_seconds=wall,
                             compute_seconds=compute, identity_json=encode(identity(job, snapshot, payload, settings)))


def expire_queued(db):
    """Release expired reservations before admission, under the claim writer lock."""
    instant = time.time()
    expired = select(PlanningExecution.job_id).where(
        PlanningExecution.job_id == PlanningJob.id, PlanningExecution.deadline <= instant).exists()
    queued = update(PlanningJob).where(PlanningJob.status == 'QUEUED')
    # Also handle a cancellation pending from before the upgrade.
    db.execute(queued.where(PlanningJob.cancel_requested.is_(True)).values(
        status='CANCELLED', finished_at=int(instant), error_code='CANCELLED',
        error_message='排队任务已取消，未保存新方案。'))
    db.execute(queued.where(expired).values(
        status='FAILED', finished_at=int(instant), error_code='WALL_BUDGET',
        error_message='排队期间已到总等待截止时间，未新增业务方案。'))


def packet(execution, result, producer):
    # Never persist a price or provider receipt as resumable evidence.
    data = dict(job=execution.job_id, generation=execution.generation,
                identity=content_hash(execution.identity_json), producer=content_hash(producer),
                allocation=recipe(result))
    return encode({'data': data, 'digest': content_hash(data)})


def check_contract(execution, current):
    expected = json.loads(execution.identity_json)
    for key in ('input_hash', 'input_fingerprint', 'request_hash', 'seed', 'actor'):
        if current[key] != expected.get(key):
            raise ApiError(409, 'INPUT_CHANGED', '任务或冻结输入已改变，请重新提交。')
    # Legacy jobs always used AMap. Rotate keys within a provider freely,
    # but never send a queued or recovered order to a different provider.
    if current.get('road_provider', 'AMAP') != expected.get('road_provider', 'AMAP'):
        raise ApiError(409, 'ROAD_POLICY_CHANGED', '地图服务已切换，请重新提交规划任务。')
    if any(current[k] != expected.get(k) for k in ('source', 'mode', 'live')):
        raise ApiError(409, 'ROAD_POLICY_CHANGED', '道路来源或实时调用权限已改变，请重新提交。')
    for key in ('rules', 'policy', 'algorithm', 'switches'):
        if current[key] != expected.get(key):
            return 'DISCARDED_CHANGED_' + key.upper()
    return None


def recover(execution, job, road, body, control, producer, changed):
    if not execution.checkpoint:
        return None, changed or 'COLD_RESTART'
    try:
        record = json.loads(execution.checkpoint)
        item = record['data']
        if (content_hash(item) != record['digest'] or item['job'] != job.id
                or not 0 < item['generation'] < execution.generation
                or item['identity'] != content_hash(execution.identity_json)):
            return None, changed or 'DISCARDED_CHECKPOINT_IDENTITY'
        if item.get('producer') != content_hash(producer):
            return None, changed or 'DISCARDED_CHECKPOINT_PRODUCER'
        control()
        data = normalize(body)
        result = replay(data, item['allocation'], road, control)
        if complete(data, result, control):
            return result, 'REPRICED_WITH_NEW_ROADS'
        return None, 'DISCARDED_INFEASIBLE'
    except StopSearch:
        raise
    except RoadError as exc:
        if exc.code in {'CANCELLED', 'WALL_BUDGET'}:
            raise
        return None, 'DISCARDED_ROAD_UNAVAILABLE'
    except (KeyError, TypeError, ValueError, ArithmeticError, IndexError):
        return None, changed or 'DISCARDED_CORRUPT_CHECKPOINT'
