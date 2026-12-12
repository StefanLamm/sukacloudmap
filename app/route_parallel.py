"""Per-job, generation-scoped CPU workers. Only the parent owns the road adapter."""
from collections import Counter
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from decimal import Decimal
import hashlib
import json
import multiprocessing as mp
import os
from pathlib import Path
import sys
from time import monotonic, process_time
from uuid import uuid4

from app.planning_content import content_hash
from app.route_metrics import evaluate_candidate
from app.route_prefix import compatible_cars, prefix_orders, quote_groups
from app.routing_engine import RoadError, StopSearch

MAX_PROPOSALS = 2048
MAX_DIRECTIONS = 100000


def resource_limit(requested, *, cores, memory_mb, jobs=1, threads=1):
    # Reserve one core and 512 MiB per coordinator. Each child receives a
    # compact sparse matrix and may load a native solver.
    return max(0, min(requested, (cores // jobs - 1) // threads,
                      (memory_mb // jobs - 512) // 384))


def _resources():
    cores = os.cpu_count() or 1
    if hasattr(os, 'sched_getaffinity'):
        cores = min(cores, len(os.sched_getaffinity(0)))
    try:
        memory = os.sysconf('SC_PAGE_SIZE') * os.sysconf('SC_PHYS_PAGES') // 2**20
        if sys.platform.startswith('linux'):
            info = Path('/proc/meminfo').read_text()
            memory = min(memory, int(info.split('MemAvailable:')[1].split()[0]) // 1024)
            cg = Path('/sys/fs/cgroup')
            if (cg / 'cpu.max').exists():
                quota, period = (cg / 'cpu.max').read_text().split()
                if quota != 'max':
                    cores = min(cores, max(1, int(quota) // int(period)))
            if (cg / 'memory.max').exists():
                cap = (cg / 'memory.max').read_text().strip()
                if cap != 'max':
                    memory = min(memory, (int(cap) - int((cg / 'memory.current').read_text())) // 2**20)
    except (OSError, KeyError, ValueError, IndexError):
        memory = 0
    return cores, max(0, memory)


# All processes of this OS user share one directory, independent of TMPDIR.
# A lease is a held descriptor, never a PID or a stale file's existence.
_coordinating = ContextVar('planning_coordinator', default=False)


def _lock_root():
    return Path('/tmp') / f'suka-search-{os.getuid()}'


@contextmanager
def _reservations():
    import fcntl
    root = _lock_root()
    root.mkdir(mode=0o700, exist_ok=True)
    if root.is_symlink() or root.stat().st_uid != os.getuid() or root.stat().st_mode & 0o077:
        raise OSError('Unsafe CPU lock directory')
    with (root / 'admission.lock').open('a') as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        occupied = set()
        for path in root.glob('*.lock'):
            if path.name == 'admission.lock':
                continue
            with path.open('a') as probe:
                try:
                    fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    occupied.add(path.name)
        def acquire(stack, prefix, count):
            for index in range(64):
                if not count:
                    return
                name = f'{prefix}{index}.lock'
                if name in occupied:
                    continue
                handle = stack.enter_context((root / name).open('a'))
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                count -= 1
            if count:
                raise OSError('No free CPU reservations')
        jobs = sum(name.startswith('job-') for name in occupied)
        yield jobs, len(occupied) - jobs, acquire


@contextmanager
def coordinator():
    """Reserve one coordinator for the full claim, including serial phases."""
    if _coordinating.get():
        yield True
        return
    with ExitStack() as stack:
        try:
            with _reservations() as (jobs, children, acquire):
                cores, memory = _resources()
                # Always permit one serial job even on an undersized host.
                allowed = not (jobs or children) or (
                    jobs + children < min(cores, 64) and (jobs + 1) * 512 + children * 384 <= memory)
                if allowed:
                    acquire(stack, 'job-', 1)
        except (OSError, ImportError, AttributeError):
            # The DB admission limit still applies. No optional worker may start.
            allowed = True
            token = _coordinating.set('serial')
        else:
            token = _coordinating.set(allowed)
        try:
            yield allowed
        finally:
            _coordinating.reset(token)


@contextmanager
def _slots(requested, details):
    with ExitStack() as stack:
        if _coordinating.get() == 'serial':
            yield 0
            return
        with _reservations() as (jobs, children, acquire):
            cores, memory = _resources()
            if not _coordinating.get():
                # Standalone callers have no outer runner lease.
                jobs += 1
                if jobs + children <= cores and jobs * 512 + children * 384 <= memory:
                    acquire(stack, 'job-', 1)
            share = resource_limit(requested, cores=cores, memory_mb=memory, jobs=jobs)
            total = max(0, min(32, cores - jobs, (memory - jobs * 512) // 384))
            granted = max(0, min(share, total - children))
            details.update(cores=cores, memory_mb=memory, solver_threads=1, host_slots=total,
                           concurrent_jobs=jobs, job_worker_limit=share, busy_workers=children)
            acquire(stack, '', granted)
        yield granted


def _metric(road, left, right):
    try:
        metric = road.known_segment(left, right)
        if isinstance(metric, dict) and all(type(metric.get(k)) is int and metric[k] >= 0 for k in ('meters', 'seconds')):
            return metric['meters'], metric['seconds'], metric.get('received_at')
    except RoadError as exc:
        if exc.code == 'CANCELLED':
            raise StopSearch('CANCELLED') from None
    except (KeyError, TypeError, ValueError):
        pass
    return None


def _snapshot(data, road, control):
    tasks = data['tasks']
    matrix = {}
    digest = hashlib.sha256(content_hash(data).encode())
    groups = quote_groups(data)
    for (warehouse, _), ids in groups:
        for key in [warehouse, *ids]:
            control()
            origin = data['warehouses'][key] if key == warehouse else tasks[key]
            for n, target in enumerate(ids):
                if n % 64 == 0:
                    control()
                if target == key:
                    continue
                if len(matrix) >= MAX_DIRECTIONS:
                    return digest.hexdigest(), matrix
                metric = _metric(road, origin, tasks[target])
                if metric:
                    digest.update(repr((key, target, metric)).encode())
                    matrix[key, target] = metric
    return digest.hexdigest(), matrix


class _Matrix:
    def __init__(self, matrix):
        self.matrix = matrix
        self.missing = Counter()

    def known_segment(self, a, b):
        edge = a['id'], b['id']
        metric = self.matrix.get(edge)
        if metric is None:
            if len(self.missing) < 512 or edge in self.missing:
                self.missing[edge] += 1
            return None
        return {'meters': metric[0], 'seconds': metric[1]}


def _dispatch(worker, output, snapshot, *args):
    """Children map one plain JSON input by descriptor. Sending a matrix as
    spawn arguments blocks the supervisor on each child's startup imports.
    """
    data, directions = json.loads(bytes(snapshot))
    matrix = {(a, b): tuple(metric) for a, b, metric in directions}
    del directions
    worker(output, data, matrix, *args)


def _worker(output, data, matrix, generation, strategy, seed, deadline, incumbent):
    """Spawn target. No settings, mapped client, or session crosses the pipe."""
    import resource
    import threading
    # A killed coordinator cannot run its finally block. Avoid orphaning
    # solvers or blocking forever on a pipe if the supervisor replaces it.
    parent = mp.parent_process()
    def guard():
        if parent is not None:
            parent.join()
            os._exit(1)
    threading.Thread(target=guard, daemon=True).start()
    for name in ('OMP_NUM_THREADS', 'OPENBLAS_NUM_THREADS', 'MKL_NUM_THREADS', 'VECLIB_MAXIMUM_THREADS'):
        os.environ[name] = '1'
    start = process_time()
    road = _Matrix(matrix)
    groups = quote_groups(data)
    pending = []
    emitted = 0
    over_bound = 0
    def flush():
        if pending:
            output.send(('rows', generation, pending))
            pending.clear()

    def control():
        if monotonic() >= cutoff or emitted >= MAX_PROPOSALS or incumbent.value == 0:
            raise StopSearch('WORKER_SLICE')

    try:
        for index, ((warehouse, signature), ids) in enumerate(groups):
            cars = compatible_cars(data, warehouse)
            if monotonic() >= deadline or emitted >= MAX_PROPOSALS:
                break
            if not cars:
                continue
            cutoff = monotonic() + (deadline - monotonic()) / (len(groups) - index)
            car = cars[seed % len(cars)]
            if car['max_pieces'] < cars[0]['max_pieces']:
                car = cars[0]
            def send(row):
                nonlocal emitted, over_bound
                if row and not row['errors'] and row['fee'] is not None:
                    # Nonnegative cost: defer high-cost *complete columns*.
                    # Never prune prefix extension or certify a bound here.
                    bound = incumbent.value
                    if bound >= 0 and Decimal(row['fee']) * 100 >= bound and emitted >= 32:
                        over_bound += 1
                        return
                    pending.append((row['vehicle_id'], tuple(row['task_ids']), signature, row['fee']))
                    emitted += 1
                    if len(pending) >= 32:
                        flush()
            try:
                control()
                if strategy == 'PREFIX':
                    for row, score in prefix_orders(data, ids, car, road, control, seed=seed + index):
                        if score[0] < 0 or score[1] < 0:
                            send(row)
                else:
                    from app.route_ortools import generate_ortools_candidates
                    group = {**data, 'tasks': {i: data['tasks'][i] for i in ids},
                             'vehicles': {v['id']: v for v in cars}}
                    def batch(specs):
                        for spec in specs:
                            control()
                            send(evaluate_candidate(group, spec['vehicle_id'], spec['task_ids'], road, control))
                        flush()
                    specs, _ = generate_ortools_candidates(group, lambda v, a, b: road.known_segment(a, b),
                        min(4., max(0., cutoff - monotonic()) * .8), seed + index,
                        lambda: incumbent.value == 0, strategy=strategy, vehicle_independent=True,
                        on_batch=batch, common_penalty_multiplier=4 if strategy == 'SIMULATED_ANNEALING' else 1)
                    batch(specs)
            except StopSearch:
                pass
            flush()
        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        output.send(('done', generation, {'pid': os.getpid(), 'source': strategy, 'seed': seed,
            'generated': emitted, 'over_incumbent_skipped': over_bound, 'cpu_seconds': round(process_time() - start, 6),
            'peak_rss_bytes': peak if sys.platform == 'darwin' else peak * 1024,
            'incumbent_cents': incumbent.value, 'missing': road.missing.most_common(64)}))
    finally:
        output.close()


def _reap(jobs):
    for process, reader in jobs:
        reader.close()
        if process.is_alive():
            process.terminate()
    for process, _ in jobs:
        process.join(.15)
        if process.is_alive():
            process.kill()
            process.join()
        process.close()


def _fill_directions(data, road, missing, control, details):
    settings = getattr(road, 'settings', None)
    if not (getattr(road, 'production_planning', False) and getattr(settings, 'road_calls_enabled', False)):
        return
    points = {**data['warehouses'], **data['tasks']}
    for (a, b), _ in missing.most_common(12):
        control()
        if b not in data['tasks'] or a not in points or a == b or _metric(road, points[a], points[b]):
            continue
        task = data['tasks'][b]
        warehouse = task['warehouse_id']
        if a != warehouse and (points[a].get('warehouse_id'), points[a].get('signature')) != (warehouse, task['signature']):
            continue
        cars = compatible_cars(data, warehouse)
        if cars and cars[0]['max_pieces'] >= task['pieces']:
            try:
                road.segment(cars[0], points[a], task, data['warehouses'][warehouse]['earliest_departure_at'])
                details['new_directions'] += 1
            except RoadError as exc:
                if exc.code == 'CANCELLED':
                    raise StopSearch('CANCELLED') from None
                details['road_failures'] += 1


def _try_improvement(data, road, best, rows, control, prices):
    """Publish a checked whole-day improvement back to running generators.
    Larger complementary moves remain available to the joint selector.
    """
    from app.route_verification import complete
    from app.routing_engine import assemble, evaluate_route
    tasks = data['tasks']
    locked = {r['vehicle_id'] for r in best['routes'] if r.get('locked')
              or data['vehicles'][r['vehicle_id']].get('locked')} if best else set()
    base = Decimal(best['total_fee']) if best else Decimal('Infinity')
    choice = None
    for row in rows:
        control()
        ids = set(row['task_ids'])
        if best:
            # Exact delta for only the displaced routes. Account for every
            # ticket switched in either direction, including costly detours.
            displaced = {r['vehicle_id']: r for r in best['routes'] if
                         r['vehicle_id'] == row['vehicle_id'] or ids.intersection(r['task_ids'])}
            if locked.intersection(displaced):
                continue
            freed = {i for r in displaced.values() for i in r['task_ids']}
            if not (freed - ids) <= prices.keys():
                continue
            cost = Decimal(best['total_fee']) + Decimal(row['fee'])
            cost -= sum(Decimal(r['fee']) for r in displaced.values())
            cost += sum(prices[i] for i in freed - ids) - sum(prices[i] for i in ids - freed)
        else:
            displaced = {}
            if not (tasks.keys() - ids) <= prices.keys():
                continue
            cost = Decimal(row['fee']) + sum(prices[i] for i in tasks.keys() - ids)
        if cost < base:
            other = [r for r in best['routes'] if r['vehicle_id'] not in displaced] if best else []
            remaining = tasks.keys() - ids - {i for r in other for i in r['task_ids']}
            base, choice = cost, (other, row, remaining)
    if choice:
        other, row, remaining = choice
        actual = evaluate_route(data, row['vehicle_id'], row['task_ids'], road, control)
        if not actual['errors']:
            result = assemble(data, [*other, actual], remaining, set())
            if complete(data, result, control) and (not best or Decimal(result['total_fee']) < Decimal(best['total_fee'])):
                return result
    return best


def collect_parallel(data, road, *, seconds, seed, control, best, publish,
                     details, requested=3, limit=MAX_PROPOSALS, worker=_worker):
    """A failed batch never invalidates a checked incumbent or skips serial rounds."""
    from app.planning_content import fee_cents
    from app.routing_engine import common_fee
    from multiprocessing.connection import wait
    started = monotonic()
    deadline = started + max(0., seconds)
    pool, seen, missing, rejected = {}, set(), Counter(), Counter()
    details.update(workers=[], budget_seconds=seconds, generated=0, priced=0, admitted=0,
                   entered_selector=0, adopted=0, limit=limit, rejected=rejected, missing_directions=0,
                   new_directions=0, road_failures=0, stop_reason='COMPLETED', serial_fallback=False,
                   verified_improvements=0, worker_failures=0, skipped=True)
    # Keep lease, checkpoint and guard exceptions outside the downgrade path.
    in_callback = False
    def tick():
        nonlocal in_callback
        in_callback = True
        control()
        in_callback = False
        if monotonic() >= deadline:
            raise StopSearch('PARALLEL_DEADLINE')
    def fallback(reason):
        details.update(stop_reason=reason, serial_fallback=True)
        return list(pool.values())
    jobs = []
    try:
        tick()
        if seconds < .75:
            return fallback('INSUFFICIENT_PHASE_BUDGET')
        if not callable(getattr(road, 'known_segment', None)):
            return fallback('MATRIX_UNAVAILABLE')
        if requested < 2 or mp.current_process().daemon:
            return fallback('RESOURCE_LIMIT')
        with _slots(requested, details) as count, ExitStack() as cleanup:
            if count < 2:
                return fallback('RESOURCE_LIMIT')
            digest, matrix = _snapshot(data, road, tick)
            generation = uuid4().hex
            if not matrix:
                return fallback('EMPTY_MATRIX')
            details.update(generation=generation, snapshot_hash=digest, measured_directions=len(matrix),
                           matrix_cap_reached=len(matrix) == MAX_DIRECTIONS, skipped=False, granted_workers=count)
            ctx = mp.get_context('spawn')
            packed = json.dumps([data, [(a, b, m) for (a, b), m in matrix.items()]],
                                separators=(',', ':'), ensure_ascii=False).encode()
            snapshot = ctx.RawArray('B', len(packed))
            memoryview(snapshot).cast('B')[:] = packed
            details['snapshot_bytes'] = len(packed)
            del packed
            incumbent = ctx.RawValue('q', fee_cents(best['total_fee']) if best else -1)
            prices = {i: Decimal(common_fee(t['pieces'], t['common_unit_price']))
                      for i, t in data['tasks'].items() if t['common_unit_price'] is not None}
            active = {}
            cleanup.callback(_reap, jobs)
            for n in range(count):
                tick()
                strategy = ('PREFIX', 'GUIDED_LOCAL_SEARCH', 'SIMULATED_ANNEALING')[n % 3]
                run_seed = (int(seed) + 104729 * (n + 1)) % 2147483647
                reader, writer = ctx.Pipe(duplex=False)
                child = ctx.Process(target=_dispatch, args=(worker, writer, snapshot, generation, strategy,
                                    run_seed, deadline - min(.3, seconds * .15), incumbent))
                try:
                    child.start()
                except BaseException:
                    reader.close()
                    raise
                finally:
                    writer.close()
                jobs.append((child, reader))
                active[reader] = strategy, run_seed
            points = {**data['warehouses'], **data['tasks']}
            while active:
                tick()
                for reader in wait(active, timeout=.02):
                    tick()
                    strategy, run_seed = active[reader]
                    try:
                        kind, received_generation, payload = reader.recv()
                    except (EOFError, OSError, TypeError, ValueError):
                        details['worker_failures'] += 1
                        del active[reader]
                        continue
                    tick()
                    if received_generation != generation:
                        rejected['STALE_GENERATION'] += 1
                        del active[reader]
                        continue
                    if kind == 'done':
                        missing.update(dict(payload.pop('missing')))
                        details['workers'].append(payload)
                        del active[reader]
                        continue
                    if kind != 'rows':
                        rejected['INVALID_MESSAGE'] += 1
                        continue
                    accepted = []
                    for vid, order, signature, estimate in payload:
                        tick()
                        details['generated'] += 1
                        car = data['vehicles'].get(vid)
                        if (not car or car.get('locked') or not order or len(order) != len(set(order)) or
                                any(i not in data['tasks'] or data['tasks'][i]['signature'] != signature for i in order)):
                            rejected['INVALID_IDENTITY'] += 1
                            continue
                        key = vid, tuple(order)
                        if key in seen:
                            rejected['DUPLICATE'] += 1
                            continue
                        seen.add(key)
                        if len(pool) >= limit:
                            rejected['CAPACITY'] += 1
                            continue
                        edges = zip([car['warehouse_id'], *order], order)
                        if any(not matrix.get((a, b)) or _metric(road, points[a], points[b]) != matrix[a, b]
                               for a, b in edges):
                            rejected['STALE_DIRECTION'] += 1
                            continue
                        details['priced'] += 1
                        row = evaluate_candidate(data, vid, order, road, tick)
                        if not row or row['errors'] or row['fee'] is None:
                            rejected['CONSTRAINT_OR_METRIC'] += 1
                            continue
                        pool[key] = {'vehicle_id': vid, 'task_ids': list(order), 'quote_signature': signature,
                                     'source': strategy, 'seed': run_seed, 'estimated_fee': estimate,
                                     'retention_fee': row['fee']}
                        accepted.append(row)
                    if accepted:
                        candidate = _try_improvement(data, road, best, accepted, tick, prices)
                        if candidate is not best:
                            tick()
                            in_callback = True
                            publish(candidate)
                            in_callback = False
                            best = candidate
                            incumbent.value = fee_cents(best['total_fee'])
                            details['verified_improvements'] += 1
        details['missing_directions'] = len(missing)
        _fill_directions(data, road, missing, tick, details)
        if details['worker_failures'] or rejected['STALE_GENERATION']:
            return fallback('WORKER_FAILED_OR_STALE')
        if not pool:
            return fallback('NO_ELIGIBLE_COLUMNS')
    except StopSearch as exc:
        if exc.reason != 'PARALLEL_DEADLINE':
            details['stop_reason'] = exc.reason
            raise
        return fallback('LATE_RESULT')
    except (OSError, RuntimeError, ValueError, ImportError, MemoryError, OverflowError) as exc:
        if in_callback:
            raise
        return fallback('PARALLEL_UNAVAILABLE_' + type(exc).__name__)
    finally:
        details.update(elapsed_seconds=round(monotonic() - started, 6), admitted=len(pool),
                       distinct_orders=len({key[1] for key in pool}),
                       missing_directions=len(missing), rejected=dict(rejected))
    return list(pool.values())
