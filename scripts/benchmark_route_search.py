"""Offline, synthetic 21-stop A/B pair. Run with python -m scripts.benchmark_route_search."""
import argparse
import json
import os
from pathlib import Path
import resource
import subprocess
import sys
from time import monotonic


def cpu_usage():
    samples = [resource.getrusage(target) for target in (resource.RUSAGE_SELF, resource.RUSAGE_CHILDREN)]
    return sum(row.ru_utime + row.ru_stime for row in samples)


def run(mode, budget, seed):
    from app.planning_content import content_hash
    from app.route_deep import optimize_deep
    from app.routing_engine import check_result, normalize
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tests'))
    from test_route_joint_reoptimization import prefix_barrier
    body, road = prefix_barrier()
    before = cpu_usage()
    started = monotonic()
    result = optimize_deep(body, road, budget, seed, wall_budget_seconds=budget,
        experiments=dict(parallel_search=mode == 'parallel', candidate_retention='diversity',
                         joint_reoptimization=True, scalable_joint_search=True, stage_budget_reservation=True))
    elapsed = monotonic() - started
    scale = 1 if sys.platform == 'darwin' else 1024
    algorithm = result['algorithm']
    details = next(s['details'] for s in algorithm['stages'] if s['stage'] == 'PARALLEL_SEARCH')
    return dict(case='SYNTHETIC_21_COLD', mode=mode, budget_seconds=budget, seed=seed,
                cores=os.cpu_count(), input_hash=content_hash(body),
                graph_hash=content_hash(sorted(road.matrix.items())),
                elapsed_seconds=round(elapsed, 4), cpu_seconds=round(cpu_usage() - before, 4),
                parent_peak_bytes=scale * resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
                max_child_peak_bytes=scale * resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss,
                total_fee=result['total_fee'], verified=check_result(normalize(body), result)['valid'],
                within_budget=elapsed <= budget, routes=len(result['routes']),
                retained=algorithm['distinct_route_count'], parallel=details,
                source_hash=algorithm['source_provenance']['app_source_hash'],
                python_version=sys.version.split()[0])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--mode', choices=['serial', 'parallel'])
    parser.add_argument('--budget', type=int, default=15)
    parser.add_argument('--seed', type=int, default=37)
    args = parser.parse_args()
    if args.mode:
        print(json.dumps(run(args.mode, args.budget, args.seed), ensure_ascii=False))
    else:
        for variant in ('serial', 'parallel'):
            subprocess.run([sys.executable, '-m', 'scripts.benchmark_route_search', '--mode', variant,
                            '--budget', str(args.budget), '--seed', str(args.seed)], check=True)
