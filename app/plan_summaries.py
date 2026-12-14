"""Compact, rebuildable projections of immutable plans and mutable job payloads."""
import json

from sqlalchemy import event, inspect, select

from app.models import PlanSummary, PlanningJob, PlanningJobSummary, PlanVersion, InputSnapshot
from app.planning_content import content_hash, encode, fee_cents


def metrics(result):
    algorithm = result.get('algorithm') or {}
    history = algorithm.get('history') or {}
    minimum = history.get('verified_min_fee')
    validation = algorithm.get('final_validation') or {}
    road_status = validation.get('mode')
    if not road_status:
        road_status = ('COMMON_ONLY' if not result['routes'] else
                       'LIVE_VERIFIED' if all(r.get('road_verified') for r in result['routes']) else 'UNVERIFIED')
    check = result['check']
    references = sum(issue['code'] == 'DRIVING_REFERENCE' for issue in check['issues'])
    return dict(
        verified_min_cents=fee_cents(minimum) if minimum is not None else None,
        verified_min_version=history.get('verified_min_version'),
        road_status=road_status,
        total_cents=fee_cents(result['total_fee']),
        dedicated_cents=fee_cents(check['dedicated_fee']),
        common_cents=fee_cents(check['common_fee']),
        covered_count=len({i for route in result['routes'] for i in route['task_ids']}
                          | {c['task_id'] for c in result['common']}),
        vehicle_count=check['used_vehicles'], valid=check['valid'], confirmable=result['confirmable'],
        unassigned_count=len(result['unassigned']), blocking_issue_count=len(check['issues']) - references,
        reference_notice_count=references, road_source=result['road_source'],
    )


def identity(row, fingerprint, status):
    return dict(plan_id=row.id, delivery_date=row.delivery_date, group_id=row.group_id, version=row.version,
                snapshot_id=row.snapshot_id, input_fingerprint=fingerprint, content_hash=row.content_hash,
                job_status=status, schema_version=1)


def build_summary(row, result, fingerprint, status):
    fields = {**identity(row, fingerprint, status), **metrics(result)}
    return PlanSummary(**fields, checksum=content_hash(fields))


def checked_metrics(row, summary, fingerprint, status):
    if summary is None:
        return None
    fields = {col.name: getattr(summary, col.name) for col in PlanSummary.__table__.columns if col.name != 'checksum'}
    try:
        if content_hash(fields) != summary.checksum:
            return None
    except (TypeError, ValueError):
        return None
    for key, expected in identity(row, fingerprint, status).items():
        if fields.pop(key) != expected:
            return None
    return fields


def projection(scope):
    return (select(PlanVersion, PlanSummary, InputSnapshot.input_fingerprint, PlanningJob.status)
            .outerjoin(PlanSummary, PlanSummary.plan_id == PlanVersion.id)
            .outerjoin(InputSnapshot, InputSnapshot.id == PlanVersion.snapshot_id)
            .outerjoin(PlanningJob, PlanningJob.id == PlanVersion.job_id)
            .where(*scope).execution_options(populate_existing=True))


def backfill_batch(db, after='', limit=50):
    """Caller owns the writer lock and commits each batch before advancing."""
    from app.plan_queries import verified_body
    from app.api import ApiError
    rows = db.execute(projection([PlanVersion.id > after]).order_by(PlanVersion.id).limit(limit)
                      .execution_options(yield_per=5))
    last, repaired, damaged, seen = None, 0, [], 0
    for row, summary, fingerprint, status in rows:
        seen += 1
        last = row.id
        if checked_metrics(row, summary, fingerprint, status) is not None:
            continue
        try:
            if not fingerprint:
                raise ValueError()
            replacement = build_summary(row, verified_body(row)['result'], fingerprint, status)
        except (ApiError, ValueError, KeyError, TypeError, AttributeError):
            damaged.append(row.id)
            continue
        db.merge(replacement)
        repaired += 1
    return dict(next_cursor=last if seen == limit else None, repaired=repaired, damaged=damaged)


def _object(value):
    try:
        obj = json.loads(value)
        if isinstance(obj, dict):
            return obj
    except (ValueError, TypeError):
        pass
    return {}


def compact_algorithm(algorithm):
    if not isinstance(algorithm, dict):
        return None
    fields = ('mode', 'route_mode', 'road_provider', 'root_version', 'stop_reason', 'elapsed_seconds', 'final_validation', 'test_experiments_override',
              'first_complete_total_wait_seconds', 'first_verified_total_wait_seconds',
              'first_history_match_total_wait_seconds', 'total_wait_elapsed_seconds')
    result = {k: algorithm[k] for k in fields if k in algorithm}
    provenance = algorithm.get('source_provenance')
    if isinstance(provenance, dict):
        result['source_provenance'] = {k: provenance[k] for k in (
            'commit', 'commit_verified', 'git_discovery_used', 'app_source_hash') if k in provenance}
    return result


def _job_result(raw):
    result = _object(raw)
    compact = {k: result[k] for k in ('_progress', 'total_fee') if k in result}
    if isinstance(result.get('check'), dict):
        compact['check'] = {'valid': result['check'].get('valid')}
        compact['algorithm'] = compact_algorithm(result.get('algorithm'))
    return encode(compact) if compact else None


def _budget(raw):
    request = _object(raw)
    return encode({k: request.get(k) for k in ('budget_seconds', 'wall_budget_seconds', 'route_mode', 'road_provider', 'root_version')})


def backfill_jobs_batch(db, after='', limit=50):
    query = (select(PlanningJob.id, PlanningJob.request, PlanningJob.result)
             .outerjoin(PlanningJobSummary, PlanningJobSummary.job_id == PlanningJob.id)
             .where(PlanningJob.id > after, PlanningJobSummary.job_id.is_(None))
             .order_by(PlanningJob.id).limit(limit))
    count, last = 0, None
    for row in db.execute(query.execution_options(yield_per=5)):
        last = row.id
        count += 1
        db.add(PlanningJobSummary(job_id=row.id, budget=_budget(row.request), summary=_job_result(row.result)))
    return dict(next_cursor=last if count == limit else None, repaired=count)


@event.listens_for(PlanningJob, 'after_insert')
@event.listens_for(PlanningJob, 'after_update')
def cache_job(mapper, connection, job):
    # Database triggers remove the old projection on payload edits, including
    # bulk progress writes. A missing cache always falls back to the source.
    state = inspect(job)
    if not any(state.attrs[k].history.has_changes() for k in ('request', 'result')):
        return
    summary = _job_result(state.dict.get('result'))
    table = PlanningJobSummary.__table__
    if state.attrs.request.history.has_changes():
        connection.execute(table.insert(), dict(job_id=job.id, budget=_budget(job.request), summary=summary))
    else:
        connection.execute(table.update().where(table.c.job_id == job.id).values(summary=summary))
