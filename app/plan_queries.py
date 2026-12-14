"""Read models for planning jobs and immutable versions, scoped to one request."""
import json
import math
from time import time as epoch_now

from sqlalchemy import case, func, select
from sqlalchemy.orm import defer

from app.api import ApiError, stamp
from app.plan_modes import lineage, plan_metadata, route_metadata
from app.models import InputSnapshot, PlanningJob, PlanningJobSummary, PlanningProgress, PlanVersion
from app.plan_summaries import projection, checked_metrics, metrics, compact_algorithm
from app.planning_budget import planning_wall_budget_seconds
from app.planning_content import content_hash, fee_text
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
        InputSnapshot.id, InputSnapshot.version, InputSnapshot.created_at, InputSnapshot.delivery_date, InputSnapshot.group_id,
        InputSnapshot.input_fingerprint, InputSnapshot.demand_revision, InputSnapshot.content_hash,
        case((InputSnapshot.input_fingerprint != context['fingerprint'], InputSnapshot.content)).label('content'),
    ).where(InputSnapshot.id.in_(ids))
    states = {}
    for snapshot in db.execute(query):
        states[snapshot.id] = {
            'snapshot_version': snapshot.version, 'snapshot_created_at': stamp(snapshot.created_at),
            'input_fingerprint': snapshot.input_fingerprint,
            'input_changed': not snapshot_input_is_current(db, snapshot, context),
        }
    if states.keys() != ids:
        raise ApiError(500, 'PLAN_INTEGRITY', '方案关联快照缺失，请联系管理员。')
    return states


def _version_fields(row, values):
    return {
        'id': row.id, 'delivery_date': row.delivery_date, 'group_id': row.group_id, 'version': row.version,
        'parent_id': row.parent_id, 'snapshot_id': row.snapshot_id, 'status': row.status,
        'content_hash': row.content_hash, 'note': row.note, 'created_at': stamp(row.created_at),
        'created_by': row.created_by_name, 'total_fee': fee_text(values['total_cents']), **values,
    }


def _summaries(db, query, *, tolerate_damage=False):
    rows = db.execute(query.options(defer(PlanVersion.content)))
    # Bound memory even during the initial read before backfill, and avoid
    # one deferred SELECT per legacy version.
    for batch in rows.partitions(10):
        checked = [(row, fingerprint, status, checked_metrics(row, summary, fingerprint, status))
                   for row, summary, fingerprint, status in batch]
        missing = [row.id for row, _, _, values in checked if values is None]
        bodies = {}
        if missing:
            bodies = {r.id: r for r in db.execute(select(PlanVersion.id, PlanVersion.content_hash, PlanVersion.content)
                                                   .where(PlanVersion.id.in_(missing)))}
        for row, fingerprint, status, values in checked:
            if values is None:
                try:
                    if not fingerprint or bodies[row.id].content_hash != row.content_hash:
                        raise ValueError()
                    values = metrics(verified_body(bodies[row.id])['result'])
                except (ApiError, ValueError, KeyError, TypeError, AttributeError):
                    if not tolerate_damage:
                        raise ApiError(500, 'PLAN_INTEGRITY', '保存内容完整性检查失败，请联系管理员。')
                    yield dict(id=row.id, version=row.version, snapshot_id=row.snapshot_id, integrity_error=True,
                               valid=False, total_cents=None, total_fee=None, input_fingerprint=fingerprint,
                               unassigned_count=None, blocking_issue_count=None, covered_count=None)
                    continue
            yield {**_version_fields(row, values), 'input_fingerprint': fingerprint, 'job_status': status}


def history_candidates(db, day, group_id, snapshot_id):
    """Price here is for screening only. Reprice before treating any plan as feasible."""
    scope = (PlanVersion.delivery_date == day, PlanVersion.group_id == group_id)
    return sorted(_summaries(db, projection(scope).execution_options(yield_per=50), tolerate_damage=True),
                  key=lambda r: (r['snapshot_id'] != snapshot_id, r['total_cents'] is None,
                                 bool(r['blocking_issue_count'] or r['unassigned_count']),
                                 r['total_cents'], -r['version']))


def reviewed_minimum(db, day, group_id, version):
    """H belongs to one particular review, never the minimum across saved prices."""
    scope = (PlanVersion.delivery_date == day, PlanVersion.group_id == group_id, PlanVersion.version == version)
    item = next(_summaries(db, projection(scope)), None)
    if item is None or item['verified_min_cents'] is None:
        return None
    return {'version': item['verified_min_version'], 'fee': fee_text(item['verified_min_cents'])}


def version_page(db, day, group_id, offset, limit, *, before_version=None):
    context = input_context(db, day, group_id=group_id)
    scope = (PlanVersion.delivery_date == day, PlanVersion.group_id == group_id)
    total, latest = db.execute(select(func.count(), func.max(PlanVersion.version)).where(*scope)).one()
    page = projection(scope).order_by(PlanVersion.version.desc())
    if before_version is not None:
        page = page.where(PlanVersion.version < before_version)
    else:
        page = page.offset(offset)
    items = list(_summaries(db, page.limit(limit)))
    states = _snapshot_states(db, {item['snapshot_id'] for item in items}, context)
    origins = lineage(db, day, group_id, {item['id'] for item in items}) if items else {}
    ambiguous = {}
    for item in items:
        item.update(states[item['snapshot_id']])
        item.update(route_metadata(item, origins[item['id']]))
        if item['route_mode'] is None and item['road_source'] == 'UNVERIFIED':
            ambiguous[item['id']] = item
    # Only ambiguous legacy receipts need the full body. Bound the batch size
    # so even a page of old plans does not load 100 full allocations at once.
    if ambiguous:
        query = (select(PlanVersion.id, PlanVersion.content_hash, PlanVersion.content)
                 .where(PlanVersion.id.in_(ambiguous)).execution_options(yield_per=10))
        for row in db.execute(query):
            ambiguous[row.id].update(plan_metadata(db, row, origin=origins[row.id]))
    return {'items': items, 'total': total, 'head_version': latest or 0,
            'next_before_version': items[-1]['version'] if len(items) == limit else None}


def _metadata(db, row, body, context=None):
    context = context or input_context(db, row.delivery_date, group_id=row.group_id)
    states = _snapshot_states(db, {row.snapshot_id}, context)
    return {**_version_fields(row, metrics(body['result'])), **states[row.snapshot_id],
            **plan_metadata(db, row, body['result'])}


def meta(db, row, context=None):
    return _metadata(db, row, verified_body(row), context)


def detail(db, row):
    body = verified_body(row)
    return {**_metadata(db, row, body), **body}


def _jobs_with_plan_id():
    cache = PlanningJobSummary
    missing = cache.job_id.is_(None)
    cursor = (select(func.max(PlanningProgress.id)).where(PlanningProgress.job_id == PlanningJob.id)
              .correlate(PlanningJob).scalar_subquery())
    return (select(func.coalesce(cursor, 0).label('progress_cursor'),
                   *(c for c in PlanningJob.__table__.columns if c.name not in ('request', 'result')),
                   case((missing, PlanningJob.request), else_=cache.budget).label('request'),
                   func.coalesce(cache.summary, PlanningJob.result).label('result'),
                   PlanVersion.id.label('plan_id'))
            .select_from(PlanningJob)
            .outerjoin(PlanVersion, PlanVersion.job_id == PlanningJob.id)
            .outerjoin(cache, cache.job_id == PlanningJob.id))


def progress_page(db, job_id, after, limit=50):
    events = PlanningProgress
    # Read status and deltas from the same database snapshot. An empty page
    # still carries completion/cancellation without reading either JSON body.
    query = (select(PlanningJob.id, PlanningJob.status, PlanningJob.cancel_requested,
                    PlanningJob.error_message, PlanVersion.id.label('plan_id'),
                    events.id.label('cursor'), events.payload)
             .select_from(PlanningJob)
             .outerjoin(PlanVersion, PlanVersion.job_id == PlanningJob.id)
             .outerjoin(events, (events.job_id == PlanningJob.id) & (events.id > after))
             .where(PlanningJob.id == job_id).order_by(events.id).limit(limit + 1))
    rows = db.execute(query).mappings().all()
    if not rows:
        raise ApiError(404, 'JOB_NOT_FOUND', '规划任务不存在。')
    state = {k: v for k, v in rows[0].items() if k not in ('cursor', 'payload')}
    items = [dict(cursor=e.cursor, progress=json.loads(e.payload)['_progress'])
             for e in rows[:limit] if e.cursor is not None]
    return {**state, 'items': items, 'server_now': stamp(epoch_now()), 'has_more': len(rows) > limit,
            'cursor': items[-1]['cursor'] if items else after}


def recent_jobs(db, day, group_id=None, *, active_only=False):
    query = _jobs_with_plan_id().where(PlanningJob.delivery_date == day, PlanningJob.group_id == group_id)
    if active_only:
        query = query.where(PlanningJob.status.in_(('QUEUED', 'RUNNING')))
    query = query.order_by(PlanningJob.created_at.desc(), PlanningJob.id.desc()).limit(20)
    return {'items': [_job_fields(job, job.plan_id) for job in db.execute(query)]}


def job_detail(db, job_id):
    row = db.execute(_jobs_with_plan_id().where(PlanningJob.id == job_id)).one_or_none()
    if row is None:
        raise ApiError(404, 'JOB_NOT_FOUND', '规划任务不存在。')
    return _job_fields(row, row.plan_id)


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
    if complete and (result.get('algorithm') or {}).get('mode') == 'DAILY_DEEP_PORTFOLIO':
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
            'route_mode':payload.get('route_mode'), 'road_provider':payload.get('road_provider'),
            'root_version':payload.get('root_version') or ((result.get('algorithm') or {}).get('root_version') if complete else None),
            'cancel_requested': job.cancel_requested, 'budget_seconds':compute_seconds,
            'wall_budget_seconds':planning_wall_budget_seconds(compute_seconds, wall_seconds),
            'server_now': stamp(epoch_now()), 'created_at': stamp(job.created_at), 'started_at': stamp(job.started_at),
            'finished_at': stamp(job.finished_at), 'error_code': job.error_code, 'error_message': job.error_message,
            'plan_id': plan_id, 'progress':progress, 'progress_cursor': getattr(job, 'progress_cursor', 0),
            'summary': {'total_fee': result['total_fee'], 'valid': result['check']['valid'],
            'algorithm': compact_algorithm(result.get('algorithm'))} if complete else None}
