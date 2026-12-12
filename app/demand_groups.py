"""Group ownership, independent day overrides and transactional cascade deletion."""
from datetime import date
import json
from types import SimpleNamespace

from sqlalchemy import delete, func, or_, select
from app.api import ApiError, event
from app.master_service import catalog
from app.models import (DailyDemand, DemandDay, DemandGroup, DemandImport, GroupArrangement,
                        InputSnapshot, PlanningJob, PlanVersion)


def get_group(db, group_id, day=None):
    group=db.get(DemandGroup,group_id)
    if not group or day is not None and group.delivery_date!=day:
        raise ApiError(404,'DEMAND_GROUP_NOT_FOUND','需求分组不存在或已删除，请重新选择。')
    return group


def group_view(group, task_count=0, total_pieces=0, snapshot_count=0, plan_count=0):
    return {'id': group.id, 'name': group.name, 'delivery_date': group.delivery_date,
            'revision': group.revision, 'task_count': task_count or 0,
            'total_pieces': int(total_pieces or 0), 'snapshot_count': snapshot_count or 0,
            'plan_count': plan_count or 0}


def group_summaries(db, day):
    """Aggregate each child table before joining, so version counts cannot multiply demand."""
    def by_group(model, *metrics):
        return (select(model.group_id, *metrics)
                .where(model.delivery_date == day, model.group_id.is_not(None))
                .group_by(model.group_id).subquery())

    tasks = by_group(DailyDemand, func.count().label('tasks'), func.sum(DailyDemand.pieces).label('pieces'))
    snapshots = by_group(InputSnapshot, func.count().label('snapshots'))
    plans = by_group(PlanVersion, func.count().label('plans'))
    query = (select(DemandGroup, tasks.c.tasks, tasks.c.pieces, snapshots.c.snapshots, plans.c.plans)
             .outerjoin(tasks, tasks.c.group_id == DemandGroup.id)
             .outerjoin(snapshots, snapshots.c.group_id == DemandGroup.id)
             .outerjoin(plans, plans.c.group_id == DemandGroup.id)
             .where(DemandGroup.delivery_date == day)
             .order_by(DemandGroup.created_at, DemandGroup.id))
    return [group_view(*row) for row in db.execute(query)]


def group_catalog(db, day, group_id=None, *, infer_regions=True):
    arrangements = None
    if group_id is not None:
        get_group(db, group_id, day)
        rows = db.scalars(select(GroupArrangement).where(GroupArrangement.group_id == group_id))
        arrangements = {
            (r.kind, r.entity_id): SimpleNamespace(**json.loads(r.payload), revision=r.revision)
            for r in rows
        }
    return catalog(db, date.fromisoformat(day), infer_regions=infer_regions, arrangements=arrangements)


def delete_group(db, group, actor_id):
    # The worker checks the job still exists before saving. Its next cancellation
    # check also sees missing jobs, preventing deleted group results reappearing.
    counts={}
    group.latest_import_id=None;db.flush()
    for model in [PlanVersion,PlanningJob,InputSnapshot,DailyDemand,GroupArrangement]:
        result=db.execute(delete(model).where(model.group_id==group.id));counts[model.__tablename__]=result.rowcount
    anchor=db.get(DemandDay,group.delivery_date)
    if anchor and anchor.latest_import_id:
        batch=db.get(DemandImport,anchor.latest_import_id)
        if batch and batch.group_id==group.id:
            replacement=db.scalar(select(DemandImport).where(DemandImport.delivery_date==group.delivery_date,
                or_(DemandImport.group_id!=group.id,DemandImport.group_id.is_(None))).limit(1))
            if replacement:anchor.latest_import_id=replacement.id;db.flush()
            else:db.delete(anchor);db.flush()
    result=db.execute(delete(DemandImport).where(DemandImport.group_id==group.id));counts['demand_imports']=result.rowcount
    event(db,actor_id,'DEMAND_GROUP_DELETED',group.id,f'删除{group.delivery_date}需求分组 {group.name}及组内需求、快照和方案')
    db.delete(group);db.flush()
    return {'deleted':True,'counts':counts}
