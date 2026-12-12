"""Read models for planning jobs and immutable versions, scoped to one request."""
import json
import math
from time import time as epoch_now

from sqlalchemy import case, func, select
from sqlalchemy.orm import defer

from app.api import ApiError, stamp
from app.models import InputSnapshot, PlanningJob, PlanVersion
from app.planning_budget import planning_wall_budget_seconds
from app.planning_content import content_hash
from app.planning_inputs import input_context, snapshot_input_is_current


def head(db, day, group_id=None, *, include_content=True):
    query = select(PlanVersion).where(PlanVersion.delivery_date == day, PlanVersion.group_id == group_id)
    if not include_content:
        query = query.options(defer(PlanVersion.content))
    return db.scalar(query.order_by(PlanVersion.version.desc()).limit(1))


def expect_head(db, day, expected, group_id=None):
    latest = head(db, day, group_id, include_content=False)
    if (latest.version if latest else 0) != expected:
        raise ApiError(409, 'PLAN_VERSION_CONFLICT', '方案已有新版本，请刷新后再保存；当前调整不会覆盖他人版本。')
    return latest


def verified_body(row):
    try:
        body = json.loads(row.content)
        if isinstance(body, dict) and content_hash(body) == row.content_hash:
            return body
    except (ValueError, TypeError):
        pass
    raise ApiError(500, 'PLAN_INTEGRITY', '保存内容完整性检查失败，请联系管理员。')


def _snapshot_states(db, ids, context):
    """Read each referenced snapshot once. Only stale fingerprints need the full comparison."""
    if not ids:
        return {}
    query = select(
        InputSnapshot.id, InputSnapshot.version, InputSnapshot.delivery_date, InputSnapshot.group_id,
        InputSnapshot.input_fingerprint, InputSnapshot.demand_revision, InputSnapshot.content_hash,
        case((InputSnapshot.input_fingerprint != context['fingerprint'], InputSnapshot.content)).label('content'),
    ).where(InputSnapshot.id.in_(ids))
    states = {}
    for snapshot in db.execute(query):
        states[snapshot.id] = {
            'snapshot_version': snapshot.version,
            'input_fingerprint': snapshot.input_fingerprint,
            'input_changed': not snapshot_input_is_current(db, snapshot, context),
        }
    if states.keys() != ids:
        raise ApiError(500, 'PLAN_INTEGRITY', '方案关联快照缺失，请联系管理员。')
    return states


def _version_fields(row, result):
    check = result['check']
    references = sum(issue['code'] == 'DRIVING_REFERENCE' for issue in check['issues'])
    return {
        'id': row.id, 'delivery_date': row.delivery_date, 'group_id': row.group_id, 'version': row.version,
        'parent_id': row.parent_id, 'snapshot_id': row.snapshot_id, 'status': row.status,
        'content_hash': row.content_hash, 'note': row.note, 'created_at': stamp(row.created_at),
        'created_by': row.created_by_name, 'total_fee': result['total_fee'], 'valid': check['valid'],
        'confirmable': result['confirmable'], 'blocking_issue_count': len(check['issues']) - references,
        'reference_notice_count': references, 'unassigned_count': len(result['unassigned']),
        'road_source': result['road_source'],
    }


def version_page(db, day, group_id, offset, limit):
    context = input_context(db, day, group_id=group_id)
    scope = (PlanVersion.delivery_date == day, PlanVersion.group_id == group_id)
    total, latest = db.execute(select(func.count(), func.max(PlanVersion.version)).where(*scope)).one()
    page = select(PlanVersion).where(*scope).order_by(PlanVersion.version.desc()).offset(offset).limit(limit)
    # Plans embed their input and road evidence. Retain only the small summaries
    # while traversing the page, then compare the distinct snapshots in one batch.
    rows = db.scalars(page.execution_options(yield_per=5))
    items = [_version_fields(row, verified_body(row)['result']) for row in rows]
    states = _snapshot_states(db, {item['snapshot_id'] for item in items}, context)
    for item in items:
        item.update(states[item['snapshot_id']])
    return {'items': items, 'total': total, 'head_version': latest or 0}


def _metadata(db, row, body, context=None):
    context = context or input_context(db, row.delivery_date, group_id=row.group_id)
    states = _snapshot_states(db, {row.snapshot_id}, context)
    return {**_version_fields(row, body['result']), **states[row.snapshot_id]}


def meta(db, row, context=None):
    return _metadata(db, row, verified_body(row), context)


def detail(db, row):
    body = verified_body(row)
    return {**_metadata(db, row, body), **body}


def _jobs_with_plan_id():
    # One plan at most per job, enforced by the unique plan_versions.job_id.
    return select(PlanningJob, PlanVersion.id).outerjoin(PlanVersion, PlanVersion.job_id == PlanningJob.id)


def recent_jobs(db, day, group_id=None, *, active_only=False):
    query = _jobs_with_plan_id().where(PlanningJob.delivery_date == day, PlanningJob.group_id == group_id)
    if active_only:
        query = query.where(PlanningJob.status.in_(('QUEUED', 'RUNNING')))
    query = query.order_by(PlanningJob.created_at.desc(), PlanningJob.id.desc()).limit(20)
    return {'items': [_job_fields(job, plan_id) for job, plan_id in db.execute(query)]}


def job_detail(db, job_id):
    row = db.execute(_jobs_with_plan_id().where(PlanningJob.id == job_id)).one_or_none()
    if row is None:
        raise ApiError(404, 'JOB_NOT_FOUND', '规划任务不存在。')
    return _job_fields(*row)


def job_view(db, job):
    plan_id = db.scalar(select(PlanVersion.id).where(PlanVersion.job_id == job.id))
    return _job_fields(job, plan_id)


def _job_fields(job, plan_id):
    # A damaged queued request must remain inspectable after the worker rejects it.
    try:
        payload = json.loads(job.request)
    except (ValueError, TypeError):
        payload = None
    if not isinstance(payload, dict):
        payload = {}
    compute_seconds = payload.get('budget_seconds', 15)
    if type(compute_seconds) is not int or compute_seconds <= 0:
        compute_seconds = 15
    wall_seconds = payload.get('wall_budget_seconds')
    if type(wall_seconds) not in (int, float) or wall_seconds <= 0 or not math.isfinite(wall_seconds):
        wall_seconds = None
    result = json.loads(job.result) if job.result else None
    progress = result.get('_progress') if isinstance(result, dict) else None
    complete = isinstance(result, dict) and 'total_fee' in result and 'check' in result
    if complete and result.get('algorithm', {}).get('mode') == 'DAILY_DEEP_PORTFOLIO':
        published=plan_id is not None and job.status in ('COMPLETED','CANCELLED')
        stage=('CANCELLED' if job.status == 'CANCELLED' else 'COMPLETE') if published else ('CANCELLED' if job.status=='CANCELLED' else 'FAILED')
        message=('已保留取消前的完整方案' if job.status == 'CANCELLED' else '深度规划已完成并保存') if published else '计算结果保留在任务中，未保存新方案'
        progress = {'stage':stage,
                    'message':message,
                    'best_fee':result['total_fee'],
                    'elapsed_seconds':result['algorithm'].get('elapsed_seconds',0)}
    elif job.status in ('FAILED','CANCELLED'):
        progress={**(progress if isinstance(progress,dict) else {}),'stage':job.status,
                  'message':job.error_message or ('已取消，未保存新方案' if job.status=='CANCELLED' else '计算未完成，未保存新方案')}
    return {'id': job.id, 'delivery_date': job.delivery_date, 'group_id':job.group_id, 'status': job.status, 'kind': job.kind,
            'cancel_requested': job.cancel_requested, 'budget_seconds':compute_seconds,
            'wall_budget_seconds':planning_wall_budget_seconds(compute_seconds, wall_seconds),
            'server_now': stamp(epoch_now()), 'created_at': stamp(job.created_at), 'started_at': stamp(job.started_at),
            'finished_at': stamp(job.finished_at), 'error_code': job.error_code, 'error_message': job.error_message,
            'plan_id': plan_id, 'progress':progress,
            'summary': {'total_fee': result['total_fee'], 'valid': result['check']['valid'],
            'algorithm': result.get('algorithm')} if complete else None}
