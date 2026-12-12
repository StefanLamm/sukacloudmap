"""Job-local candidate accounting and scheduling. No cross-job caches."""
import logging
from time import monotonic

from app.route_prefix import quote_groups
from app.routing_engine import RoadError, StopSearch

log = logging.getLogger(__name__)


class SearchContext:
    def __init__(self, budget, switches, data, road):
        self.budget, self.switches, self.road = budget, switches, road
        self.data = data
        self.stages = []
        self.archive = getattr(road, 'job_trace', None)
        self.entered_orders = 0
        self.replaced_orders = 0
        self.orders = set()
        self.snapshot_count = None

    def record(self, action, *args):
        if self.archive is None:
            return
        try:
            getattr(self.archive, action)(*args)
        except StopSearch:
            # Optional archival can run out of time, never extend the job.
            self.archive = None
        except Exception as exc:
            self.archive = None
            log.warning('planning_trace_interrupted type=%s', type(exc).__name__)

    def merge(self, observed, retention, phase):
        pending = tuple(retention.pending) if retention and self.archive else ()
        if retention is not None:
            retention.flush()
            observed.clear()
            observed.update(retention.entries)
        current = {key[1] for key in observed}
        self.entered_orders += len(current - self.orders)
        self.replaced_orders += len(self.orders - current)
        self.orders = current
        self.record('batch', observed, phase, (key for key in pending if key not in observed))

    def counts(self, chosen):
        return dict(entered_order_events=self.entered_orders, replaced_order_events=self.replaced_orders,
                    retained_orders=len(self.orders),
                    final_orders_from_pool=sum(tuple(r['task_ids']) in self.orders for r in chosen['routes']))

    def direction_count(self):
        return self.road.stats().get('job_measured_directions', 0)

    def refresh_reason(self, reserve):
        if self.snapshot_count is None:
            return 'NO_EARLIER_SNAPSHOT'
        if self.direction_count() - self.snapshot_count < max(8, self.snapshot_count // 10):
            return 'LIMITED_ROAD_GROWTH'
        if min(.75 * self.budget.seconds - self.budget.compute(),
               self.budget.wall_seconds - self.budget.elapsed() - reserve) < 2:
            return 'RESERVE'
        # Require distinct connected starts within an eligible KM group.
        # Lookups read the current batch only and never request a new road.
        end = monotonic() + .25
        def known(origin, destination):
            if monotonic() >= end:
                return False
            try:
                return self.road.known_segment(origin, destination) is not None
            except RoadError as exc:
                if exc.code in ('CANCELLED', 'WALL_BUDGET'):
                    raise StopSearch(exc.code) from exc
                return False
            except (KeyError, TypeError, ValueError):
                return False

        for (warehouse, _), ids in quote_groups(self.data):
            depot = self.data['warehouses'][warehouse]
            tasks = self.data['tasks']
            if tasks[ids[0]]['quote']['mode'] != 'KM':
                continue
            connected = 0
            for left in ids:
                self.budget.control()
                if monotonic() >= end:
                    return 'PROBE_LIMIT'
                if not known(depot, tasks[left]):
                    continue
                if any(known(tasks[left], tasks[right]) for right in ids if left != right):
                    connected += 1
                    if connected >= 2:
                        return 'CONNECTED_KM_GROWTH'
        return 'NO_CONNECTED_KM_GROUP'
