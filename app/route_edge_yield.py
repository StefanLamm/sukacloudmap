"""Batch feedback for direction discovery on an immutable job-local road batch."""
from decimal import Decimal
from time import monotonic

from app.route_metrics import evaluate_candidate
from app.route_verification import complete
from app.routing_engine import assemble, common_fee, evaluate_route


class EdgeYield:
    """Only checked whole-order savings count. Unknown/flat gain ends reordering."""
    def __init__(self, data, road, incumbent, keep, details, phase_seconds, control):
        self.data, self.road, self.keep, self.control = data, road, keep, control
        self.best = incumbent if incumbent and complete(data, incumbent, control) else None
        self.started = self.batch_start = monotonic()
        self.deadline = None if phase_seconds is None else self.started + phase_seconds
        self.qps = max(1, int(getattr(road.settings, 'road_qps', 3)))
        self.size = max(8, min(60, self.qps * 2))
        self.pending = self.flat = self.checked = 0
        self.details = details
        self.base_fee = self.fee
        self.calls = road.stats().get('calls', 0)
        self.chains = getattr(getattr(road, 'deep_experiments', None), 'chain_scheduling', False)
        if self.chains:
            details.update(replacement_trials=0, exchange_trials=0, replacement_gains=0,
                           exchange_gains=0, ready_paths_examined=0)
        details.update(yield_batches=[], yield_fallback=None, dynamic_batch_size=self.size)

    @property
    def fee(self):
        return Decimal(self.best['total_fee']) if self.best else None

    def _try_paths(self, paths):
        # Consider an extra dedicated trip in place of a set of common tickets.
        # This probe never asks for a missing direction or changes the original fleet.
        if self.best is None or not callable(self.keep):
            return
        if self.chains:
            for path in paths:
                self.control()
                self.details['ready_paths_examined'] += 1
                self._try_replacement(path)
            return
        common = {i['task_id'] for i in self.best['common']}
        used = {r['vehicle_id'] for r in self.best['routes']}
        fleet = sorted((v for v in self.data['vehicles'].values() if v['available'] and v['id'] not in used),
                       key=lambda v: (v['max_pieces'], v['id']))
        for path in paths:
            self.control()
            ids = [b for _, b in path]
            if not common.issuperset(ids):
                continue
            pieces = sum(self.data['tasks'][i]['pieces'] for i in ids)
            car = next((v for v in fleet if v['warehouse_id'] == path[0][0] and v['max_pieces'] >= pieces), None)
            if not car:
                continue
            proposal = evaluate_candidate(self.data, car['id'], ids, self.road, self.control)
            if not proposal or proposal['errors'] or not proposal['fee']:
                continue
            replaced = sum(Decimal(row['fee']) for row in self.best['common'] if row['task_id'] in ids)
            if Decimal(proposal['fee']) >= replaced:
                continue
            route = evaluate_route(self.data, car['id'], ids, self.road, self.control)
            candidate = assemble(self.data, [*self.best['routes'], route], common.difference(ids), set())
            self.checked += 1
            if complete(self.data, candidate, self.control) and Decimal(candidate['total_fee']) < self.fee:
                self.keep(candidate)
                self.best = candidate
                common.difference_update(ids)
                fleet.remove(car)

    def _try_replacement(self, path):
        """Rebuild at most two active lines. Compare the whole order, including displaced stops."""
        tasks, vehicles = self.data['tasks'], self.data['vehicles']
        ids = [b for _, b in path]
        chosen = set(ids)
        depot = path[0][0]
        common = {r['task_id'] for r in self.best['common']}
        lines = {r['vehicle_id']: r for r in self.best['routes']}
        touched = [v for v, r in lines.items() if chosen.intersection(r['task_ids'])]
        if len(touched) > 2:
            return
        load = sum(tasks[i]['pieces'] for i in ids)
        fleet = sorted((v for v in vehicles if vehicles[v]['available'] and
                        vehicles[v]['warehouse_id'] == depot and vehicles[v]['max_pieces'] >= load),
                       key=lambda v: (vehicles[v]['max_pieces'], v))
        # Capacity-sorted spare, participating cars, or a compatible car to free.
        if not touched:
            spare = next((v for v in fleet if v not in lines), None)
            fleet = ([spare] if spare else []) + [v for v in fleet if v in lines and
                tasks[lines[v]['task_ids'][0]]['signature'] == tasks[ids[0]]['signature']][:3]
        else:
            fleet = [v for v in touched if v in fleet]
        for car in fleet:
            self.control()
            removed = touched or ([car] if car in lines else [])
            others = [v for v in removed if v != car]
            remainder = [[i for i in lines[v]['task_ids'] if i not in chosen] for v in removed]
            rest = [i for group in remainder for i in group]
            mode = 'exchange' if others else 'replacement'
            self.details[mode + '_trials'] += 1
            new_common = common - chosen
            assignments = [(car, ids)]
            if others and rest:
                # Both concatenations preserve the order within each untouched subsequence.
                orders = [rest]
                if all(remainder):
                    orders.append([*remainder[1], *remainder[0]])
                options = [evaluate_candidate(self.data, others[0], order, self.road, self.control)
                           for order in orders]
                feasible = [p for p in options if p and not p['errors'] and p['fee'] is not None]
                if not feasible:
                    continue
                best_rest = min(feasible, key=lambda p: (Decimal(p['fee']), p['meters']))
                assignments.append((others[0], best_rest['task_ids']))
            elif rest:
                if any(tasks[i]['common_unit_price'] is None for i in rest):
                    continue
                new_common.update(rest)
            # A proposal must price on already measured directions before any strict binding.
            proposals = [evaluate_candidate(self.data, car, ids, self.road, self.control)]
            if others and rest:
                proposals.append(best_rest)
            if any(not p or p['errors'] or p['fee'] is None for p in proposals):
                continue
            old_cost = sum(Decimal(lines[v]['fee']) for v in removed)
            old_cost += sum(Decimal(r['fee']) for r in self.best['common'] if r['task_id'] in chosen)
            new_cost = sum(Decimal(p['fee']) for p in proposals)
            new_cost += sum(Decimal(common_fee(tasks[i]['pieces'], tasks[i]['common_unit_price']))
                            for i in new_common - common)
            if new_cost >= old_cost:
                continue
            routes = [r for v, r in lines.items() if v not in removed]
            routes.extend(evaluate_route(self.data, v, order, self.road, self.control) for v, order in assignments)
            candidate = assemble(self.data, routes, new_common, set())
            self.checked += 1
            if complete(self.data, candidate, self.control) and Decimal(candidate['total_fee']) < self.fee:
                self.keep(candidate)
                self.best = candidate
                self.details[mode + '_gains'] += 1
                return

    def _batch_paths(self, ready):
        """Rank measured KM paths by avoidable cost. Leave room for complementary exchanges."""
        if not self.chains or self.best is None:
            return ready[:8]
        tasks = self.data['tasks']
        owners = {i: r['vehicle_id'] for r in self.best['routes'] for i in r['task_ids']}
        cost = {r['vehicle_id']: Decimal(r['fee']) for r in self.best['routes']}
        common = {r['task_id']: Decimal(r['fee']) for r in self.best['common']}
        groups = [[], [], []]
        for path in ready:
            self.control()
            involved = {owners[b] for _, b in path if b in owners}
            if len(involved) > 2:
                continue
            origin = self.data['warehouses'][path[0][0]]
            meters = 0
            for _, b in path:
                row = self.road.known_segment(origin, tasks[b])
                if not row or 'meters' not in row:
                    break
                meters += row['meters']
                origin = tasks[b]
            else:
                # Displaced tickets, residual routes and surcharges still require exact pricing.
                potential = sum(cost[v] for v in involved) + sum(common.get(b, 0) for _, b in path)
                potential -= Decimal(tasks[path[0][1]]['quote']['per_km']) * meters / 1000
                if potential > 0:
                    groups[len(involved)].append((potential, path))
        ranked = [sorted(group, reverse=True)[:8] for group in groups]
        return [group[i][1] for i in range(8) for group in ranked if i < len(group)][:8]

    def observe(self, ready_paths, *, throttle=False, final=False):
        """A bounded exploration window gives way to the original remaining order."""
        if self.details['yield_fallback']:
            return
        self.pending += int(not final)
        tight = self.deadline is not None and self.deadline - monotonic() <= min(
            5., (self.deadline - self.started) * .10)
        if self.pending < self.size and not (tight or throttle or final):
            return
        if not self.pending:
            return
        previous = self.fee
        if not tight and not throttle:
            self._try_paths(self._batch_paths(ready_paths))
        ready_paths.clear()
        now = monotonic()
        duration = max(.000001, now - self.batch_start)
        gain = max(Decimal('0'), previous - self.fee) if previous is not None else None
        self.flat = 0 if gain else self.flat + 1
        stats = self.road.stats()
        calls = stats.get('calls', 0)
        self.details['yield_batches'].append({
            'calls': calls - self.calls, 'directions': self.pending,
            'elapsed_seconds': round(duration, 6), 'checked_total': self.checked,
            'whole_order_gain': format(gain, '.2f') if gain is not None else None,
            'gain_per_second': round(float(gain) / duration, 6) if gain is not None else None,
        })
        self.pending, self.batch_start, self.calls = 0, now, calls
        if self.base_fee is not None:
            self.details['fee_reduction'] = format(self.base_fee - self.fee, '.2f')
        self.details['candidate_count'] = self.checked
        if throttle:
            self.details['yield_fallback'] = 'PROVIDER_THROTTLED'
        elif tight:
            self.details['yield_fallback'] = 'RESERVE_FINAL_CONFIRMATION'
        elif self.flat >= (4 if self.chains else 2):
            self.details['yield_fallback'] = 'NO_VERIFIED_GAIN'
