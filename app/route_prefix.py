"""Bounded open-route growth. A losing prefix is a state, never a price bound."""
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from random import Random

from app.route_metrics import evaluate_candidate
from app.routing_engine import RoadError, StopSearch, common_fee


def quote_groups(data):
    groups = defaultdict(list)
    for key, task in sorted(data['tasks'].items()):
        if task['signature']:
            groups[task['warehouse_id'], task['signature']].append(key)
    return sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))


def compatible_cars(data, warehouse):
    return sorted((car for car in data['vehicles'].values() if car['available']
                   and not car.get('locked') and car['warehouse_id'] == warehouse),
                  key=lambda car: (-car['max_pieces'], car['id']))


def prefix_orders(data, ids, car, road, control, *, width=8, seed=0):
    """Yield feasible measured orders. Endpoints compete on four independent rankings."""
    tasks = data['tasks']
    warehouse = data['warehouses'][car['warehouse_id']]
    capacity = car['max_pieces']
    values = {i: Decimal(common_fee(tasks[i]['pieces'], tasks[i]['common_unit_price']) or '0') for i in ids}
    mandatory = {i for i in ids if tasks[i]['common_unit_price'] is None}
    rng = Random(seed)
    tie = {i: rng.random() for i in ids}
    # Each state stores order, load, common alternative, required coverage and
    # least time-window slack along the route. Only "width" states survive.
    frontier = [((), 0, Decimal(0), 0, float('inf'))]
    while frontier:
        candidates = {}
        for order, load, cost, hard, slack in frontier:
            used = set(order)
            left = tasks[order[-1]] if order else warehouse
            arcs = []
            for key in ids:
                control()
                if key in used or load + tasks[key]['pieces'] > capacity:
                    continue
                try:
                    metric = road.known_segment(left, tasks[key])
                except RoadError as exc:
                    if exc.code == 'CANCELLED':
                        raise StopSearch('CANCELLED') from None
                    continue
                except (KeyError, TypeError, ValueError):
                    continue
                if isinstance(metric, dict) and type(metric.get('meters')) is int and metric['meters'] >= 0:
                    arcs.append((metric['meters'], tie[key], key))
            # Leave room for compulsory and costly off-axis stops.
            arcs.sort()
            alternate = sorted(arcs, key=lambda a: (a[2] not in mandatory, -values[a[2]], a))
            for _, _, item in dict.fromkeys(arcs[:width] + alternate[:width // 2]):
                control()
                path = order + (item,)
                row = evaluate_candidate(data, car['id'], path, road, control)
                if row is None or row['errors'] or row['fee'] is None:
                    continue
                task = tasks[item]
                end = datetime.fromisoformat(row['arrival_end_at'])
                remaining = (datetime.fromisoformat(task['close_at']) - end).total_seconds() + 60 * task['unload_minutes']
                state = path, row['pieces'], cost + values[item], hard + int(item in mandatory), min(slack, remaining)
                net = Decimal(row['fee']) - state[2]
                # Potential savings estimate is for work order only. It is
                # deliberately optimistic and never used for proof or pruning.
                potential = net - sum((values[a[2]] for a in alternate[:width]
                                       if a[2] != item and tasks[a[2]]['pieces'] <= capacity - state[1]), Decimal())
                candidates[path] = (state, row, (-state[3], net, row['meters']), potential)
        if not candidates:
            break
        ranks = [sorted(candidates, key=key) for key in (
            lambda p: candidates[p][2],
            lambda p: (candidates[p][3], candidates[p][2]),
            lambda p: (-candidates[p][0][4], candidates[p][1]['meters']),
            lambda p: (-candidates[p][0][1], candidates[p][2]))]
        frontier = []
        for path in dict.fromkeys(item for group in zip(*ranks) for item in group):
            state, row, score, _ = candidates[path]
            frontier.append(state)
            yield row, score
            if len(frontier) == width:
                break
