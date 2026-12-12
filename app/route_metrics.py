"""Fast proposals from measured road metrics, never final road evidence.

These compact estimates omit all geometry. A caller must materialize accepted
routes through evaluate_route and independently check the complete allocation.
Unknown edges return None so the normal road adapter retains responsibility.
"""
from datetime import datetime
from app.routing_engine import RoadError, advance_stop, preflight_route, price_route, problem


def evaluate_candidate(data, vehicle_id, ids, road, control=None):
    trace=getattr(road,'route_stage_trace',None)
    if trace is not None:
        trace.route('CENTRAL_METRIC_REQUEST',{'vehicle_id':vehicle_id,'task_ids':ids},
                    scope='JOB_EVALUATOR_REQUESTS')
    lookup=getattr(road,'known_segment',None)
    if not callable(lookup):return None
    errors=[]
    result={'vehicle_id':vehicle_id,'task_ids':list(ids),'meters':0,'seconds':0,'pieces':0,
            'fee':None,'errors':errors,'_estimated':True}
    vehicle=data['vehicles'].get(vehicle_id)
    prepared = preflight_route(data, vehicle, result)
    if prepared is None:
        return result
    selected, surcharge = prepared
    origin=data['warehouses'][vehicle['warehouse_id']]
    leave=datetime.fromisoformat(origin['earliest_departure_at'])
    result['departure_at']=leave.isoformat()
    for task in selected:
        if control:control()
        try:segment=lookup(origin,task)
        except (KeyError,ValueError,TypeError,RoadError):return None
        if not isinstance(segment,dict):
            diagnostics=getattr(road,'search_diagnostics',None)
            if diagnostics is not None:diagnostics.missing(origin,task)
            return None
        meters,seconds=segment.get('meters'),segment.get('seconds')
        if any(isinstance(n,bool) or not isinstance(n,int) or n<0 for n in (meters,seconds)):return None
        try:
            _, _, leave = advance_stop(leave, task, seconds, errors)
        except OverflowError:
            errors.append(problem('TIME_RANGE','行驶或卸货时长超出可表示的日期范围',task_id=task['id']));return result
        result['meters']+=meters;result['seconds']+=seconds
        origin=task
    result['arrival_end_at']=leave.isoformat()
    if errors and getattr(road,'force_refresh',False):return None
    result['fee']=price_route(selected[0]['quote'], result['meters'], len(selected), surcharge)
    return result
