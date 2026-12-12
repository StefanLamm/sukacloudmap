"""Collect promising directed connections outside native callbacks.

Coordinates order proposals only. Every usable metric comes from the normal
road adapter, including its cache, shared QPS, cancellation and wall deadline.
The finite neighbourhood is a search operator, never an API call allowance.
"""
from collections import Counter, defaultdict
from decimal import Decimal
from heapq import heapify, heappop, heappush
from math import cos, radians
from time import monotonic

from app.routing_engine import RoadError, StopSearch, common_fee


def compatible_edge_proposals(data, *, neighbours=6, incumbent=None, control=lambda:None,
                              initial_measurements=False, km_neighbours=None):
    groups, fleet = defaultdict(list), defaultdict(list)
    for car in data['vehicles'].values():
        if car['available']:
            fleet[car['warehouse_id']].append(car)
    for item, task in data['tasks'].items():
        if task['signature'] is not None and any(
                c['max_pieces'] >= task['pieces'] for c in fleet[task['warehouse_id']]):
            groups[task['warehouse_id'], task['signature']].append(item)
    proposed = {}
    def add(origin, destination, priority=1):
        t = data['tasks'][destination]
        a = data['warehouses'].get(origin) or data['tasks'][origin]
        if origin == destination:
            return
        load = t['pieces'] + (a['pieces'] if origin in data['tasks'] else 0)
        cars = [c for c in fleet[t['warehouse_id']] if c['max_pieces'] >= load]
        if not cars:
            return
        opportunity = Decimal(common_fee(t['pieces'], t['common_unit_price']) or '0')
        mandatory = t['common_unit_price'] is None
        key = origin, destination
        row = (not mandatory, priority, -opportunity,
               min(cars, key=lambda c: (c['max_pieces'], c['id'])))
        if key not in proposed or priority < proposed[key][1]:
            proposed[key] = row
    def distance(a, b):
        try:
            latitude = (float(a['latitude']) + float(b['latitude'])) / 2
            return ((float(a['longitude']) - float(b['longitude'])) * cos(radians(latitude))) ** 2 + (
                float(a['latitude']) - float(b['latitude'])) ** 2
        except (KeyError, TypeError, ValueError):
            return float('inf')
    for (warehouse, _), ids in sorted(groups.items()):
        width = neighbours
        if km_neighbours and len(ids) > 8 and data['tasks'][ids[0]]['quote']['mode'] == 'KM':
            width = max(width, km_neighbours)
        for item in sorted(ids):
            control()
            add(warehouse, item, 0)
            nearest = sorted((i for i in ids if i != item), key=lambda i: (
                distance(data['tasks'][item], data['tasks'][i]), i))[:width]
            for other in nearest:
                add(item, other)
                add(other, item)
    # Entire current lines remain intact. Extra measured bridges allow later
    # operators to move whole tails or activate common tickets/idle vehicles.
    if incumbent:
        common = {row['task_id'] for row in incumbent['common']}
        for route in incumbent['routes']:
            if not route['task_ids']:
                continue
            if initial_measurements:
                origin = data['vehicles'][route['vehicle_id']]['warehouse_id']
                for item in route['task_ids']:
                    add(origin, item, -1)
                    origin = item
            end = route['task_ids'][-1]
            task = data['tasks'][end]
            eligible = [i for i in common if data['tasks'][i]['warehouse_id'] == task['warehouse_id']
                        and data['tasks'][i]['signature'] == task['signature']]
            for other in sorted(eligible, key=lambda i: (distance(task, data['tasks'][i]), i))[:neighbours]:
                add(end, other, 0)
                add(other, end, 0)
    def rank(pair):
        (a, b), row = pair
        if initial_measurements:
            points = data['warehouses'] if a in data['warehouses'] else data['tasks']
            return (row[0], row[1], distance(points[a], data['tasks'][b]), row[2], a, b)
        return (row[0], row[2], row[1], a, b)
    return [(a, b, row[3]) for (a, b), row in sorted(proposed.items(), key=rank)]


def _km_candidate_paths(data, proposals, control):
    """Plausible short and longer routes on the existing directed neighbourhood.

    These are requests for evidence, not route prices or feasible assignments.
    Each starts at its warehouse, fits one current vehicle and uses only
    compatible legs the baseline was already willing to query.
    """
    tasks = data['tasks']
    capacity = defaultdict(int)
    for car in data['vehicles'].values():
        if car['available']:
            warehouse = car['warehouse_id']
            capacity[warehouse] = max(capacity[warehouse], car['max_pieces'])
    exits = defaultdict(list)
    starts = []
    for a, b, _ in proposals:
        control()
        if (tasks[b]['quote'] or {}).get('mode') not in ('KM', 'KM_REGION'):
            continue
        if a == tasks[b]['warehouse_id']:
            starts.append((a, b))
        else:
            exits[a].append(b)
    paths = set()
    for warehouse, first in starts:
        # Two different first hops provide alternative whole routes, while
        # bounding the work independently of the number of possible tours.
        for second in exits[first][:2]:
            control()
            load = tasks[first]['pieces'] + tasks[second]['pieces']
            route = [(warehouse, first), (first, second)]
            paths.add(tuple(route))
            seen = {first, second}
            while len(route) < 24:
                control()
                last = route[-1][1]
                following = next((i for i in exits[last] if i not in seen
                                  and load + tasks[i]['pieces'] <= capacity[warehouse]), None)
                if following is None:
                    break
                route.append((last, following))
                seen.add(following)
                load += tasks[following]['pieces']
            paths.add(tuple(route))
    return paths


def _replacement_paths(data, proposals, incumbent, control):
    """Try suffix moves and exchanges on active KM cars within the same quoted group."""
    if not incumbent:
        return set()
    tasks = data['tasks']
    exits = defaultdict(list)
    for a, b, _ in proposals:
        exits[a].append(b)
    paths = set()
    for row in incumbent['routes']:
        ids = row['task_ids']
        if not ids or tasks[ids[0]]['quote']['mode'] not in ('KM', 'KM_REGION'):
            continue
        car = data['vehicles'][row['vehicle_id']]
        warehouse = car['warehouse_id']
        # Retain most of the existing tour; the other car can inherit the displaced end.
        for length in (len(ids), len(ids) - 1):
            control()
            prefix = ids[:length]
            used = set(prefix)
            remaining = car['max_pieces'] - sum(tasks[i]['pieces'] for i in prefix)
            end = prefix[-1] if prefix else warehouse
            for item in exits[end][:12]:
                if (item in used or tasks[item]['pieces'] > remaining or
                        tasks[item]['signature'] != tasks[ids[0]]['signature']):
                    continue
                order = [*prefix, item]
                if order != ids:
                    paths.add(tuple(zip([warehouse, *prefix], order)))
    return paths


class _KmGapOrder:
    """Reorder only slots already occupied by candidate KM directions."""

    def __init__(self, data, proposals, paths, lookup, points, control, diagnostics, protected, *, dynamic=False,
                 ranking_hint=None, chain_scheduling=False):
        self.stats = diagnostics
        self.dynamic = dynamic
        self.chain_scheduling = chain_scheduling
        self.active_chain = None
        self.chain_value = []
        self.ready_paths = []
        self.paths = []
        self.opportunity = Counter()
        self.routes = defaultdict(list)
        self.pending = []
        self.support = Counter()
        self.ready = Counter()
        self.known = {}
        hint_metres = {}
        for path in sorted(paths):
            control()
            missing = set()
            for edge in path:
                if edge not in self.known:
                    control()
                    a, b = edge
                    metric = lookup(points[a], points[b])
                    self.known[edge] = metric is not None
                    if dynamic:
                        if metric and 'meters' in metric:
                            hint_metres[edge] = metric['meters']
                        elif callable(ranking_hint):
                            hint = ranking_hint(points[a], points[b])
                            if hint is not None:
                                hint_metres[edge] = hint
                                diagnostics['historical_ranking_hints'] = diagnostics.get('historical_ranking_hints', 0) + 1
                if not self.known[edge]:
                    missing.add(edge)
            if not missing:
                continue
            number = len(self.pending)
            self.pending.append(missing)
            self.paths.append(path)
            if dynamic:
                # An upper bound for ordering only, never a candidate price.
                potential = sum(Decimal(common_fee(data['tasks'][b]['pieces'],
                                data['tasks'][b]['common_unit_price']) or '0') for _, b in path)
                # Unknown legs still need fresh evidence. A historical scalar
                # only breaks ranking ties and never satisfies a missing leg.
                per_km = Decimal(data['tasks'][path[0][1]]['quote']['per_km'])
                potential -= per_km * sum(hint_metres.get(edge, 0) for edge in path) / 1000
                self.chain_value.append(potential)
                for edge in missing:
                    self.opportunity[edge] = max(self.opportunity[edge], potential)
            for edge in missing:
                self.routes[edge].append(number)
                self.support[edge] += 1
            if len(missing) == 1:
                self.ready[next(iter(missing))] += 1
        self.rows = {(a, b): (index, car) for index, (a, b, car) in enumerate(proposals)
                     if (a, b) in self.routes and (a, b) not in protected}
        # Preserve the original slots for mandatory stops, and the exact order
        # of a supplied incumbent's legs before its independent fresh replay.
        self.mandatory = {i for i, t in data['tasks'].items() if t['common_unit_price'] is None}
        self.heaps = {False: [], True: []}
        for edge in self.rows:
            self.heaps[edge[1] in self.mandatory].append((self.rank(edge), edge))
        for heap in self.heaps.values():
            heapify(heap)
        self.taken = set()
        self.slots = 0
        self.original = {flag: [edge for edge in self.rows if (edge[1] in self.mandatory) == flag][::-1]
                         for flag in (True, False)}
        diagnostics.update(km_candidate_paths=len(paths), km_paths_missing_roads=len(self.pending),
                           km_single_gap_queries=0, km_reused_direction_queries=0,
                           km_paths_with_all_directions_added=0)
        if chain_scheduling:
            diagnostics.update(chain_starts=0, chain_followups=0, chain_failures=0)

    def rank(self, edge):
        # A direction that completes a route wins. Otherwise favour a
        # direction used by several still viable paths. Familiar baseline
        # ordering breaks ties, including failed/abandoned alternatives.
        if self.chain_scheduling:
            return (not self.support[edge], -self.ready[edge], -self.opportunity[edge],
                    -self.support[edge], self.rows[edge][0])
        return (-self.ready[edge], -self.support[edge], -self.opportunity[edge], self.rows[edge][0])

    def next(self, a, b, car):
        if (a, b) not in self.rows:
            return a, b, car
        self.slots += 1
        if self.dynamic and self.slots % 12 == 0:
            queue = self.original[b in self.mandatory]
            while queue and queue[-1] in self.taken:
                queue.pop()
            edge = queue.pop()
            self.taken.add(edge)
            return *edge, self.rows[edge][1]
        mandatory = b in self.mandatory
        if self.active_chain is not None:
            pending = self.pending[self.active_chain]
            for edge in self.paths[self.active_chain]:
                if (edge in pending and edge in self.rows and edge not in self.taken
                        and (edge[1] in self.mandatory) == mandatory):
                    self.stats['chain_followups'] += 1
                    self.taken.add(edge)
                    return *edge, self.rows[edge][1]
        heap = self.heaps[mandatory]
        while heap:
            rank, edge = heappop(heap)
            if edge not in self.taken and rank == self.rank(edge):
                if self.chain_scheduling and (self.active_chain is None or not self.pending[self.active_chain]):
                    options = [n for n in self.routes[edge] if len(self.pending[n]) > 1 and self.chain_value[n] > 0]
                    if options:
                        self.active_chain = max(options, key=lambda n: self.chain_value[n] / len(self.pending[n]))
                        self.stats['chain_starts'] += 1
                self.taken.add(edge)
                return edge[0], edge[1], self.rows[edge][1]
        raise RuntimeError('Missing scheduled KM direction')

    def observed(self, edge, available, queried):
        if edge not in self.routes:
            return
        if queried:
            self.stats['km_single_gap_queries'] += int(self.ready[edge] > 0)
            self.stats['km_reused_direction_queries'] += int(self.support[edge] > 1)
        changed = set()
        for number in self.routes[edge]:
            missing = self.pending[number]
            if edge not in missing:
                continue
            missing.remove(edge)
            if not available:
                if self.active_chain == number:
                    self.stats['chain_failures'] += 1
                # This path cannot be completed in this pass. Its remaining
                # legs keep their votes from other successful alternatives.
                for other in missing:
                    self.support[other] -= 1
                changed.update(missing)
                missing.clear()
            elif len(missing) == 1:
                last = next(iter(missing))
                self.ready[last] += 1
                changed.add(last)
            elif not missing:
                self.stats['km_paths_with_all_directions_added'] += 1
                if self.dynamic and not self.stats.get('yield_fallback'):
                    self.ready_paths.append(self.paths[number])
        for other in changed:
            if other in self.rows:
                heappush(self.heaps[other[1] in self.mandatory], (self.rank(other), other))


def collect_promising_edges(data, road, control, *, incumbent=None, phase_wall_seconds=None, diagnostics=None, keep=None):
    started = monotonic()
    result = {'method':'COMPATIBLE_DIRECTED_NEIGHBOUR_DISCOVERY', 'new_network_calls':0,
              'proposed_directions':0, 'already_known':0, 'measured_directions':0,
              'failures':{}, 'candidate_count':0, 'fee_reduction':'0.00',
              'geometry_used_for_cost_or_time':False, 'total_call_limit':None}
    if diagnostics is not None:
        diagnostics.update(result)
        result = diagnostics
    result['phase_wall_seconds'] = phase_wall_seconds
    def tick():
        control()
        if phase_wall_seconds is not None and monotonic()-started >= phase_wall_seconds:
            raise StopSearch('EDGE_DISCOVERY_TIME_SHARE')
    if not getattr(road, 'production_planning', False):
        return {**result, 'skipped':True, 'stop_reason':'FROZEN_ROAD_COMPARISON_NO_HTTP', 'elapsed_seconds':0.}
    if not getattr(road.settings, 'road_calls_enabled', False):
        return {**result, 'skipped':True, 'stop_reason':'LIVE_CALLS_DISABLED', 'elapsed_seconds':0.}
    lookup = getattr(road, 'known_segment', None)
    if not callable(lookup):
        # Truck receipts bind the actual vehicle profile and departure time.
        # A missing shared matrix is an unsupported discovery capability, not
        # an infeasible task; normal per-vehicle road evaluation still applies.
        return {**result, 'skipped':True,
                'stop_reason':'VEHICLE_DEPENDENT_ADAPTER_NO_MATRIX', 'elapsed_seconds':0.}
    before = road.stats().get('calls', 0)
    points = {**data['warehouses'], **data['tasks']}
    try:
        # Grow only same-quote KM coverage. Road collection still yields at
        # the original phase deadline and uses the same shared pacer.
        width = None
        if (getattr(getattr(road, 'deep_experiments', None), 'chain_scheduling', False)
                and phase_wall_seconds is not None and phase_wall_seconds >= 45):
            width = min(24, 12 + int(phase_wall_seconds / 90))
            result['km_neighbours'] = width
        proposals = compatible_edge_proposals(data, incumbent=incumbent, control=tick,
            initial_measurements=getattr(road, 'fresh_only', False), km_neighbours=width)
        result['proposed_directions'] = len(proposals)
        gap_order = None
        prioritize = getattr(getattr(road, 'deep_experiments', None), 'prioritize_km_bridges', False)
        chain = getattr(getattr(road, 'deep_experiments', None), 'chain_scheduling', False)
        dynamic = chain or getattr(getattr(road, 'deep_experiments', None), 'dynamic_edge_priority', False)
        result['direction_order'] = 'DYNAMIC' if dynamic else 'KM_ROUTE_GAPS' if prioritize else 'BASELINE'
        feedback = None
        if dynamic:
            from app.route_edge_yield import EdgeYield
            feedback = EdgeYield(data, road, incumbent, keep, result, phase_wall_seconds, tick)
        if prioritize or dynamic:
            paths = _km_candidate_paths(data, proposals, tick)
            if chain:
                extra = _replacement_paths(data, proposals, feedback.best, tick)
                result.update(replacement_paths=len(extra - paths), direction_order='KM_CHAIN_CLOSURE')
                paths.update(extra)
            protected = set()
            if incumbent and getattr(road, 'fresh_only', False):
                for route in incumbent['routes']:
                    start = data['vehicles'][route['vehicle_id']]['warehouse_id']
                    ids = route['task_ids']
                    protected.update(zip([start, *ids], ids))
            gap_order = _KmGapOrder(data, proposals, paths, lookup, points, tick, result, protected,
                                    dynamic=dynamic, ranking_hint=None if chain else getattr(road, 'ranking_hint', None),
                                    chain_scheduling=chain)
        served = set()
        original = iter(proposals)
        for a, b, car in proposals:
            tick()
            if feedback is not None and result.get('yield_fallback'):
                gap_order = None
                a, b, car = next(row for row in original if row[:2] not in served)
            elif gap_order is not None:
                a, b, car = gap_order.next(a, b, car)
            served.add((a, b))
            if lookup(points[a], points[b]) is not None:
                result['already_known'] += 1
                if gap_order is not None:
                    gap_order.observed((a, b), available=True, queried=False)
                continue
            throttle = False
            try:
                road.segment(car, points[a], points[b],
                             data['warehouses'][car['warehouse_id']]['earliest_departure_at'])
                result['measured_directions'] += 1
                if gap_order is not None:
                    gap_order.observed((a, b), available=True, queried=True)
            except RoadError as exc:
                if exc.code in {'CANCELLED', 'WALL_BUDGET'}:
                    raise StopSearch(exc.code) from None
                if gap_order is not None:
                    gap_order.observed((a, b), available=False, queried=True)
                result['failures'][exc.code] = result['failures'].get(exc.code, 0) + 1
                throttle = exc.code in {'ROAD_QPS_LIMIT', 'ROAD_CALL_BUDGET'}
            if feedback is not None and gap_order is not None:
                feedback.observe(gap_order.ready_paths, throttle=throttle)
        if feedback is not None and gap_order is not None:
            feedback.observe(gap_order.ready_paths, final=True)
        result['stop_reason'] = 'PROPOSALS_EXHAUSTED'
    except StopSearch as exc:
        result['stop_reason'] = exc.reason
        if exc.reason != 'EDGE_DISCOVERY_TIME_SHARE':
            raise
    finally:
        result.update(new_network_calls=max(0, road.stats().get('calls', 0)-before),
                      elapsed_seconds=round(monotonic()-started,6), skipped=False)
    return result
