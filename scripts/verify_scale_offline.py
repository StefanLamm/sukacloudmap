"""Offline deep planning and independent checks on the fixed 800-store directed grid."""
import argparse
from datetime import datetime, timezone
import json
import multiprocessing
import os
from pathlib import Path
import resource
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from scripts.benchmark_planning import GridRoad, scale_input


class FixedGrid(GridRoad):
    adaptive_budget = True

    def known_segment(self, a, b):
        ax, ay = self.points[a['id']]
        bx, by = self.points[b['id']]
        meters = (0 if a['id'] == b['id'] else
                  100 + 100 * (abs(ax - bx) + abs(ay - by)) + (25 if a['id'] > b['id'] else 0))
        return dict(meters=meters, seconds=meters * 3 // 25)


def run(compute, wall, seed):
    from app.plan_service import verify_deep_result
    from app.planning_content import content_hash
    from app.route_deep import optimize_deep
    from app.route_verification import recipe
    from app.routing_engine import normalize, check_result
    from app.source_provenance import app_source_inventory

    source, body, points = scale_input()
    if source['api_use_prohibited'] is not True:
        raise ValueError('Offline fixture required')
    before = app_source_inventory()['app_source_hash']
    data = normalize(body)
    available = sum(v['available'] for v in data['vehicles'].values())
    road = FixedGrid(points, {})
    start = time.monotonic()
    first = []
    def checkpoint(_result):
        if not first:
            first.append(time.monotonic() - start)
    road.save_incumbent = checkpoint
    result = optimize_deep(body, road, compute, seed, wall_budget_seconds=wall)
    solve_seconds = time.monotonic() - start
    verify_deep_result(body, result, road)
    proof = check_result(data, result)
    for route in result['routes']:
        for segment in route['segments']:
            req = segment['request']
            metric = road.known_segment({'id': req['from_id']}, {'id': req['to_id']})
            if any(segment[k] != metric[k] for k in metric):
                raise ValueError('Grid proof failed')
    elapsed = time.monotonic() - start
    algo = result['algorithm']
    verified = (proof == result['check'] and proof['valid'] and proof['task_count'] == 800
                and proof['total_pieces'] == 24000 and available == 50 and proof['used_vehicles'] <= available
                and not result['unassigned'] and result['fees_complete'] and road.stats()['calls'] == 0)
    stages = [{k: stage.get(k) for k in ('stage', 'elapsed_seconds', 'total_fee', 'fee_reduction')}
              | {'stop_reason': stage.get('details', {}).get('stop_reason')} for stage in algo['stages']]
    parallel = next((s['details'] for s in algo['stages'] if s['stage'] == 'PARALLEL_SEARCH'), {})
    return {
        'scope': 'SYNTHETIC_SOLVER_AND_VERIFICATION_ONLY', 'real_order_savings_evidence': False,
        'finished_at_utc': datetime.now(timezone.utc).isoformat(), 'app_hash_at_start': before,
        'app_hash_at_end': app_source_inventory()['app_source_hash'], 'dataset': source['id'],
        'dataset_hash': content_hash(source), 'input_hash': content_hash(body), 'road_version': source['road_fixture']['version'],
        'seed': seed, 'available': available, 'compute_limit_seconds': compute, 'wall_limit_seconds': wall,
        'compute_seconds': algo['compute_seconds'], 'solver_seconds': solve_seconds,
        'first_complete_seconds': first[0] if first else None, 'verification_finished_seconds': elapsed,
        'stop_reason': algo['stop_reason'], 'verified': verified, 'within_wall': elapsed <= wall,
        'within_compute': algo['compute_seconds'] <= compute, 'proof': proof, 'road': road.stats(),
        'allocation': recipe(result), 'common_stores': len(result['common']), 'stages': stages,
        'parallel': {k: v for k, v in parallel.items() if isinstance(v, (int, float, str, bool))},
        'parent_peak_rss_bytes': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * (1 if sys.platform == 'darwin' else 1024),
        'active_children_at_end': len(multiprocessing.active_children()), 'logical_cpus': os.cpu_count(),
    }


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', required=True, type=Path)
    parser.add_argument('--compute', type=int, default=45)
    parser.add_argument('--wall', type=int, default=90)
    parser.add_argument('--seed', type=int, default=190)
    args = parser.parse_args()
    path = args.output.resolve()
    if path.is_relative_to(ROOT) or path.exists():
        parser.error('Select a new file outside the source directory')
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    report = run(args.compute, args.wall, args.seed)
    with path.open('x') as stream:
        os.fchmod(stream.fileno(), 0o600)
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print({k: report[k] for k in ('verified', 'within_compute', 'within_wall', 'verification_finished_seconds', 'proof')})
    if not all(report[k] for k in ('verified', 'within_compute', 'within_wall')):
        sys.exit(1)
