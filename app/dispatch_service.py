"""Manual dispatch constraints and bounded searches over frozen delivery inputs."""
from datetime import datetime
from decimal import Decimal
from itertools import pairwise
from math import ceil

from pydantic import BaseModel, ConfigDict, Field

from app.api import ApiError
from app.auto_dedicated import allocate_dedicated
from app.delivery_modes import allows_common, allows_dedicated
from app.routing_engine import (StopSearch, assemble, common_fee, compare_manual, evaluate_route,
                                money, normalize, preflight_route)
from app.search_policy import production_search_control


class DispatchLocks(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    vehicle: list[str] = Field(default_factory=list, max_length=10000)
    order: list[str] = Field(default_factory=list, max_length=10000)
    routes: list[str] = Field(default_factory=list, max_length=50)
    mode: list[str] = Field(default_factory=list, max_length=10000)


def _lock_conflict(message):
    raise ApiError(422, 'DISPATCH_LOCK_CONFLICT', message)


def _lines(draft):
    return {r['vehicle_id']: r['task_ids'] for r in draft['routes']}


def _assignments(lines):
    return {i: car for car, ids in lines.items() for i in ids}


def validate_dispatch(body, draft, locks):
    """Each lock is anchored to the submitted draft, including unsaved edits."""
    data = normalize(body)
    lines = _lines(draft)
    automatic = draft.get('auto_dedicated_ids', [])
    ids = [i for r in draft['routes'] for i in r['task_ids']] + draft['common_ids'] + draft['unassigned_ids'] + automatic
    if (len(lines) != len(draft['routes']) or not lines.keys() <= data['vehicles'].keys()
            or any(not line for line in lines.values())):
        raise ApiError(422, 'DISPATCH_VEHICLE', '请检查车辆是否存在，移除空线路并合并重复车辆的线路。')
    if set(ids) != data['tasks'].keys() or len(ids) != len(data['tasks']):
        raise ApiError(422, 'TASK_COVERAGE', '草稿须覆盖全部门店，每家门店只能有一项配送安排。')
    anchored = DispatchLocks.model_validate(locks or {})
    assigned = _assignments(lines)
    if not set(anchored.routes) <= lines.keys():
        _lock_conflict('只能锁定草稿中已安排门店的整条线路。')
    if not set(anchored.vehicle + anchored.order) <= assigned.keys():
        _lock_conflict('锁定车辆归属或相对顺序前，请先指定车辆。')
    if not set(anchored.mode) <= assigned.keys() | set(automatic) | set(draft['common_ids']):
        _lock_conflict('锁定配送方式前，请先选择专车或共配。')
    return data, anchored


def _prove_locks(draft, locks, final, common):
    """Recheck all four constraints independently of the candidate search."""
    before = _lines(draft)
    after = {v: r['task_ids'] for v, r in final.items()}
    original, current = _assignments(before), _assignments(after)
    if any(before[v] != after.get(v) for v in locks.routes):
        _lock_conflict('整条线路已锁定，不能增删或调整站点。')
    if any(original[i] != current.get(i) for i in locks.vehicle + locks.order):
        _lock_conflict('车辆归属或相对顺序已锁定，不能变更车辆。')
    order = set(locks.order)
    for car in {original[i] for i in order}:
        if [i for i in before[car] if i in order] != [i for i in after[car] if i in order]:
            _lock_conflict('不能改变已锁定站点的相对顺序。')
    was_common = set(draft['common_ids'])
    for i in locks.mode:
        if i not in (common if i in was_common else current):
            _lock_conflict('无法满足已锁定的配送方式，请检查专车容量、报价及送达时限。')


def _hard_errors(route):
    return [e for e in route['errors'] if e['code'] != 'ROAD_TIME_UNVERIFIED']


def _restrictions(data, car, ids):
    candidate = dict(vehicle_id=car, task_ids=ids, errors=[])
    preflight_route(data, data['vehicles'][car], candidate)
    return candidate['errors']


def _route_cost(route):
    if not route:
        return (0, Decimal(0), 0, 0)
    return (len(_hard_errors(route)) + int(route['fee'] is None),
            Decimal(route['fee'] or '0'), 1, route['meters'])


def _difference(after, before):
    return tuple(a - b for a, b in zip(after, before))


def _sum(left, right):
    return tuple(a + b for a, b in zip(left, right))


def allocate_dispatch(body, draft, road, control=None, *, optimize_routes=False, optimize_remaining=False, locks=None):
    """Search feasible relocations. Only the two affected lines are evaluated.

    The incumbent remains intact until a complete move is better. A vehicle
    lock permits resequencing. Order anchors stay on their original vehicle
    while free stops can move across them. A line lock also bars insertions.
    """
    data, anchors = validate_dispatch(body, draft, locks)
    # The existing allocator already preserves explicit vehicles and modes.
    # Retain exhaustive small searches whenever it can express every lock.
    if not optimize_remaining and not anchors.routes and not (optimize_routes and anchors.order):
        result = allocate_dedicated(body, draft, road, control, optimize_routes=optimize_routes)
        if result['algorithm']['stop_reason'] in {'CANCELLED', 'WALL_BUDGET'}:
            raise StopSearch(result['algorithm']['stop_reason'])
        _prove_locks(draft, anchors, {r['vehicle_id']: r for r in result['routes']},
                     {r['task_id'] for r in result['common']})
        result['algorithm'].update(locks=anchors.model_dump(), optimize_remaining=False)
        return result

    control = production_search_control(road, control)
    tasks = data['tasks']
    lines = _lines(draft)
    routes = {v: evaluate_route(data, v, ids, road, control) for v, ids in lines.items()}
    assigned = _assignments(lines)
    common = set(draft['common_ids'])
    automatic = set(draft.get('auto_dedicated_ids', []))
    missing = set(draft['unassigned_ids']) | automatic
    fixed, ordered, sealed, mode = map(set, (anchors.vehicle, anchors.order, anchors.routes, anchors.mode))
    vehicles = sorted(v for v, row in data['vehicles'].items() if row['available'] and v not in sealed)
    candidates = 0
    optimize = optimize_routes or optimize_remaining
    shared_prices = {i: common_fee(t['pieces'], t['common_unit_price']) for i, t in tasks.items()}
    mandatory = automatic | {i for i, fee in shared_prices.items() if fee is None}

    def priority(i):
        return (i not in mode or i not in automatic, i not in missing, i not in mandatory, -tasks[i]['pieces'], i)

    def evaluate(car, ids):
        nonlocal candidates
        if control:
            control()
        candidates += 1
        return evaluate_route(data, car, ids, road, control)

    def relocate(item):
        src = assigned.get(item)
        if src in sealed or item in ordered or (item in mode and item in common):
            return False
        unrestricted = optimize_remaining and item not in fixed
        if not unrestricted and item not in automatic and (not src or not optimize):
            return False
        row = tasks[item]
        price = shared_prices[item]
        shared_cost = (int(price is None), Decimal(price or '0'), 0, 0)
        prior = (_route_cost(routes[src]) if src else shared_cost if item in common else (1, Decimal(0), 0, 0))
        best, move = (0, Decimal(0), 0, 0), None
        # A transfer requires evaluating the source after removal only once.
        transfer = unrestricted or item in automatic
        remainder = [i for i in routes[src]['task_ids'] if i != item] if src else []
        reduced = evaluate(src, remainder) if transfer and remainder else None
        removal = _difference(_route_cost(reduced), prior)
        if (unrestricted and item not in mode and item not in automatic and item not in common
                and allows_common(row['delivery_mode']) and price is not None):
            delta = _sum(removal, shared_cost)
            if delta < best:
                best, move = delta, (None, None)
        if allows_dedicated(row['delivery_mode']):
            for dest in vehicles if transfer else [src]:
                previous = routes.get(dest)
                ids = remainder if src == dest else previous['task_ids'] if previous else []
                if _restrictions(data, dest, ids + [item]):
                    continue
                for pos in range(len(ids) + 1):
                    trial = ids[:pos] + [item] + ids[pos:]
                    if previous and previous['task_ids'] == trial:
                        continue
                    route = evaluate(dest, trial)
                    if route['fee'] is None or _hard_errors(route):
                        continue
                    delta = _difference(_route_cost(route), _route_cost(previous))
                    if src != dest:
                        delta = _sum(delta, removal)
                    if delta < best:
                        best, move = delta, (dest, route)
        if move is None:
            return False
        target, chosen = move
        if src and src != target:
            if reduced:
                routes[src] = reduced
            else:
                del routes[src]
        missing.discard(item)
        if target:
            routes[target] = chosen
            assigned[item] = target
            common.discard(item)
        else:
            common.add(item)
            assigned.pop(item, None)
        return True

    def rank():
        costs = [_route_cost(r) for r in routes.values()]
        conflicts = sum(c[0] for c in costs) + sum(shared_prices[i] is None for i in common)
        fee = sum(c[1] for c in costs) + sum(Decimal(shared_prices[i] or '0') for i in common)
        return (len(missing & mode), conflicts + len(missing), fee, len(routes), sum(c[3] for c in costs))

    def free_capacity():
        # A necessary transfer to common delivery can cost more on its own.
        # Test a second complete allocation before committing those transfers.
        nonlocal routes, assigned, common, missing
        movable = {i for i, car in assigned.items() if car not in sealed and i not in mandatory
                   and i not in fixed and i not in ordered and i not in mode}
        if not movable:
            return False
        original, score = (routes, assigned, common, missing), rank()
        routes, assigned, common, missing = routes.copy(), assigned.copy(), common.copy(), missing.copy()
        try:
            for car in sorted({assigned[i] for i in movable}):
                left = [i for i in routes[car]['task_ids'] if i not in movable]
                if left:
                    routes[car] = evaluate(car, left)
                else:
                    del routes[car]
            for item in movable:
                del assigned[item]
                common.add(item)
            for item in sorted(missing | movable, key=priority):
                if control:
                    control()
                relocate(item)
        except StopSearch:
            routes, assigned, common, missing = original
            raise
        if rank() < score:
            return True
        routes, assigned, common, missing = original
        return False

    def combine_shared():
        # For a fixed starting price, neither stop may pay for a dedicated
        # truck alone. Try adjacent pairs of compatible, high-fee stops.
        idle = [v for v in vehicles if v not in routes]
        if not idle or missing:
            return False
        groups = {}
        for i in sorted(common - mode):
            row = tasks[i]
            if row['quote'] and shared_prices[i] is not None:
                groups.setdefault((row['warehouse_id'], row['signature']), []).append(i)
        changed = False
        for group in groups.values():
            group.sort(key=lambda i: -Decimal(shared_prices[i]))
            for a, b in pairwise(group):
                if control:
                    control()
                if a not in common or b not in common:
                    continue
                price = Decimal(shared_prices[a]) + Decimal(shared_prices[b])
                for car in idle:
                    if _restrictions(data, car, [a, b]):
                        continue
                    routes_to_try = (evaluate(car, [a, b]), evaluate(car, [b, a]))
                    chosen = min(routes_to_try, key=_route_cost)
                    if _hard_errors(chosen) or chosen['fee'] is None or Decimal(chosen['fee']) >= price:
                        continue
                    routes[car] = chosen
                    assigned[a] = assigned[b] = car
                    common.difference_update((a, b))
                    idle.remove(car)
                    changed = True
                    break
                if not idle:
                    return changed
        return changed

    reason = 'SEARCH_COMPLETED' if optimize or automatic else 'MANUAL_RECALCULATED'
    try:
        for step in range(3 if optimize else 1):
            changed = False
            for item in sorted(tasks if optimize else automatic, key=priority):
                if control:
                    control()
                if relocate(item):
                    changed = True
            if optimize_remaining and step == 0:
                if missing and free_capacity():
                    changed = True
                if combine_shared():
                    changed = True
            if not changed:
                break
    except StopSearch as exc:
        if exc.reason != 'TIME_BUDGET':
            raise
        reason = exc.reason
    _prove_locks(draft, anchors, routes, common)
    reasons = {i: '没有找到满足容量、时窗、报价与锁定条件的可用专车，请调整线路。' for i in missing & automatic}
    result = assemble(data, list(routes.values()), common, missing, reasons)
    result['algorithm'] = dict(
        mode='MANUAL_OPTIMIZED' if optimize else 'MANUAL_AUTO_DEDICATED' if automatic else 'MANUAL',
        stop_reason=reason, seed=0, candidate_count=candidates, optimality_proven=False,
        automatic_dedicated_ids=sorted(automatic), locks=anchors.model_dump(), optimize_remaining=optimize_remaining)
    return result


def _risk(data, routes):
    """Find the tightest arrival or start-of-unloading deadline, including waiting."""
    reserve = None
    limiting = None
    for route in routes:
        for error in _hard_errors(route):
            if error['code'] not in {'LATEST_ARRIVAL', 'BUSINESS_CLOSED'}:
                task = data['tasks'].get(error.get('task_id'))
                prefix = f"{task['code']} " if task else ''
                return False, prefix + error['message'], 0
        for stop in route['stops']:
            task = data['tasks'][stop['task_id']]
            for limit, observed, label in (('latest_arrival_at', 'arrival_at', '到店'),
                                           ('close_at', 'unload_start_at', '开始卸货')):
                if not task.get(limit):
                    continue
                margin = (datetime.fromisoformat(task[limit]) - datetime.fromisoformat(stop[observed])).total_seconds()
                if reserve is None or margin < reserve:
                    reserve, limiting = margin, f"{task['code']} {label}"
    if reserve is None:
        return True, '符合时窗限制', 0
    if reserve < 0:
        return False, f'{limiting}超时 {ceil(-reserve/60)} 分钟', reserve
    return True, f'{limiting}余量最小，剩 {int(reserve//60)} 分钟', reserve


def insertion_options(data, draft, locks, item, car, road, control=None):
    """Quote the net effect of both sides of a transfer, including shared delivery."""
    lines = _lines(draft)
    source = _assignments(lines).get(item)
    if item not in data['tasks'] or car not in data['vehicles']:
        raise ApiError(422, 'DISPATCH_REFERENCE', '门店或车辆不在当前方案的冻结输入中。')
    if source == car:
        raise ApiError(422, 'DISPATCH_ALREADY_ASSIGNED', '门店已在目标车辆，请直接调整站序。')
    if (source in locks.routes or car in locks.routes or item in locks.vehicle or item in locks.order
            or item in locks.mode and item in draft['common_ids']):
        _lock_conflict('当前锁定条件不允许调入，请先解除对应的锁定。')
    control = production_search_control(road, control)
    ids = lines.get(car, [])
    before, after = [], []
    task = data['tasks'][item]
    # Any insertion has the same membership. Reject static conflicts before
    # even requesting the original route or a reduced source line.
    errors = _restrictions(data, car, ids + [item])
    if errors:
        notice = errors[0]['message']
        if errors[0]['code'] == 'CAPACITY':
            spare = data['vehicles'][car]['max_pieces'] - sum(data['tasks'][i]['pieces'] for i in ids)
            notice = f"容量不足，还剩 {max(0, spare)} 件，调入 {task['pieces']} 件后超出 {task['pieces'] - spare} 件"
        return {'items': [dict(position=pos + 1, delta_meters=None, delta_fee=None, feasible=False, notice=notice)
                          for pos in range(len(ids) + 1)]}
    shared = common_fee(task['pieces'], task['common_unit_price']) if item in draft['common_ids'] else '0'
    if source:
        before.append(evaluate_route(data, source, lines[source], road, control))
        left = [i for i in lines[source] if i != item]
        if left:
            after.append(evaluate_route(data, source, left, road, control))
    if ids:
        before.append(evaluate_route(data, car, ids, road, control))
    ranked = []
    for n in range(len(ids) + 1):
        if control:
            control()
        target = evaluate_route(data, car, ids[:n] + [item] + ids[n:], road, control)
        updated = after + [target]
        feasible, notice, reserve = _risk(data, updated)
        if any(e['code'] == 'ROAD_TIME_UNVERIFIED' for r in updated for e in r['errors']):
            notice += '，货车限行与计划发车时间待核验'
        if any(s['source'] == 'DRIVING' for r in updated for s in r['segments']):
            notice += '，普通驾车仅供参考'
        meters = fee = None
        if all(r['fee'] is not None for r in before + updated):
            meters = sum(r['meters'] for r in updated) - sum(r['meters'] for r in before)
            if shared is not None:
                fee = sum(Decimal(r['fee']) for r in updated) - sum(Decimal(r['fee']) for r in before) - Decimal(shared)
        if feasible and fee is None:
            notice += '，原费用不完整，无法比较差额'
        rank = (not feasible, fee is None, fee or 0, -reserve, meters or 0, n)
        ranked.append((rank, dict(position=n + 1, delta_meters=meters, delta_fee=None if fee is None else money(fee),
                                  feasible=feasible, notice=notice)))
    return {'items': [row for _, row in sorted(ranked)]}


def preview_dispatch(data, draft, previous, road, reusable, control=None):
    """Only immutable parent lines may be reused. Never use a client-supplied fare or time."""
    prior = {r['vehicle_id']: r for r in previous['routes']}
    lines = _lines(draft)
    changed = prior.keys() - lines.keys()
    routes = []
    for vehicle, ids in lines.items():
        if control:
            control()
        saved = prior.get(vehicle)
        if saved and ids == saved['task_ids'] and reusable(saved):
            routes.append(saved)
        else:
            changed.add(vehicle)
            routes.append(evaluate_route(data, vehicle, ids, road, control))
    automatic = draft.get('auto_dedicated_ids', [])
    pending = {i: '待完整核算时自动分配专车' for i in automatic}
    result = assemble(data, routes, draft['common_ids'], draft['unassigned_ids'] + automatic, pending)
    compare_manual(result, previous)
    result.update(confirmable=False, execution_scope='PREVIEW_ONLY',
                  algorithm=dict(mode='MANUAL_PREVIEW', automatic_dedicated_ids=automatic,
                                 road_stats=road.stats(), reused_vehicle_ids=sorted(lines.keys() - changed)))
    return {'result': result, 'changed_vehicle_ids': sorted(changed)}
