"""Batch feedback for direction discovery on an immutable job-local road batch."""
from decimal import Decimal
from time import monotonic

from app.route_metrics import evaluate_candidate
from app.route_verification import complete
from app.routing_engine import assemble, evaluate_route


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
        details.update(yield_batches=[], yield_fallback=None, dynamic_batch_size=self.size)

    @property
    def fee(self):
        return Decimal(self.best['total_fee']) if self.best else None

    def _try_paths(self, paths):
        # Consider an extra dedicated trip in place of a set of common tickets.
        # This probe never asks for a missing direction or changes the original fleet.
        if self.best is None or not callable(self.keep):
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
            self._try_paths(ready_paths[:8])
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
        elif self.flat >= 2:
            self.details['yield_fallback'] = 'NO_VERIFIED_GAIN'
