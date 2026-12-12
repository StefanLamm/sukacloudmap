"""Audit a pinned 225-store reference or run a strictly offline, no-hint search.

Invoke as a script from either an exported baseline or the candidate root.
Outputs contain hashes and counters only. No provider, accounts or business writes.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import resource
import sys
from time import monotonic
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.planning_content import content_hash
from app.route_deep import optimize_deep
from app.route_verification import recipe, replay
from app.routing_engine import normalize
from app.source_provenance import app_source_inventory
from scripts.benchmark_algorithms import FrozenEvidenceRoad
from scripts.evaluate_controlled_general import audit


class DemandRoad(FrozenEvidenceRoad):
    """Expose only already requested edges. No HTTP and no simulated provider latency."""
    production_planning = True
    settings = SimpleNamespace(road_calls_enabled=True, road_qps=30)
    def __init__(self, path, **kwargs):
        super().__init__(path, **kwargs)
        self.seen = set()
        self.route_seed_samples = {}

    def stats(self):
        return {**super().stats(), 'job_measured_directions': len(self.seen)}

    def known_segment(self, origin, destination):
        if (origin['id'], destination['id']) in self.seen:
            return super().known_segment(origin, destination)
        return None

    def segment(self, vehicle, origin, destination, departure):
        row = super().segment(vehicle, origin, destination, departure)
        self.seen.add((origin['id'], destination['id']))
        return row


def run(args):
    body = json.loads(args.input.read_bytes())
    expected = json.loads(args.proof.read_bytes())
    data = normalize(body)
    source = app_source_inventory()['app_source_hash']
    road = (DemandRoad if args.cache == 'demand' else FrozenEvidenceRoad)(args.graph, load_hints=False)
    road.route_seed_samples = {}
    road.adaptive_budget = True
    if content_hash(body) != expected['input_hash'] or road.graph_hash != expected['graph_hash']:
        raise ValueError('输入或路网指纹不一致，不能与历史参考价比较')
    if args.mode != 'cold':
        raw = args.witness.read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected['plan_sha256']:
            raise ValueError('历史方案指纹不一致')
        witness = json.loads(gzip.decompress(raw))
    history = None
    fragments = []
    if args.mode == 'fragments':
        # Pass only prefixes through the same observer as compatible history.
        # No whole order, original price, or common assignment enters the solver.
        from app.plan_history import History
        for spec in recipe(witness)['routes']:
            count = len(spec['task_ids']) // 2
            if count:
                fragments.append({'vehicle_id': spec['vehicle_id'], 'task_ids': spec['task_ids'][:count]})

        class FragmentReview(History):
            def review(self, data, road, control, keep, observe):
                for spec in fragments:
                    control()
                    observe(spec)
                    self.fragments += 1

        road.plan_history = FragmentReview([{'version': 1}], None)
    if args.mode == 'inherit':
        from app.plan_history import History
        history = History([{'version': 1, 'total_fee': witness['total_fee']}],
                          lambda _: {'input': body, 'result': witness})
        history.latest_fee, history.latest_version = witness['total_fee'], 1
        road.plan_history = history
    switches = None
    if args.order != 'default':
        switches = {'critical_edge_collection': True, 'prioritize_km_bridges': args.order == 'fixed',
                    'dynamic_edge_priority': args.order == 'dynamic'}
    started = monotonic()
    if args.mode == 'replay':
        result = replay(data, recipe(witness), road)
    else:
        result = optimize_deep(body, road, args.compute, args.seed, wall_budget_seconds=args.wall,
                               experiments=switches)
    elapsed = monotonic() - started
    # Independent audit uses the full frozen graph, never a warm hint during search.
    checker = FrozenEvidenceRoad(args.graph, load_hints=False)
    try:
        checked = audit(body, result, checker)
    finally:
        checker.close()
        road.close()
    if not checked['valid'] or result.get('confirmable') or checked['external_calls']:
        raise ValueError('整单或证据口径未通过独立核验')
    algorithm = result.get('algorithm', {})
    first = algorithm.get('diagnostics', {}).get('first_complete_elapsed_seconds')
    if history:
        # The monotonic event timestamps predate the audit. Use the same
        # time origin as the solver, including time spent checking the result.
        if first is not None:
            algorithm['first_complete_total_wait_seconds'] = first
        history.finish(result, monotonic() - started)
    report = {
        'scope': 'OFFLINE_REFERENCE_ONLY', 'mode': args.mode, 'cache': args.cache,
        'seed': args.seed, 'source_hash': source, 'same_source': source == app_source_inventory()['app_source_hash'],
        'input_hash': content_hash(body), 'graph_hash': road.graph_hash, 'fleet_hash': content_hash(body['vehicles']),
        'quote_hash': content_hash({i:t['signature'] for i,t in data['tasks'].items()}),
        'tasks': len(data['tasks']), 'pieces': sum(t['pieces'] for t in data['tasks'].values()),
        'compute_limit': args.compute if args.mode != 'replay' else None,
        'wall_limit': args.wall if args.mode != 'replay' else None, 'elapsed': round(elapsed, 6),
        'switches': algorithm.get('experiments'), 'stop': algorithm.get('stop_reason'),
        'first_complete': first,
        'verified': checked['valid'], 'used_vehicles': checked['used_vehicles'],
        'total_fee': result['total_fee'], 'common_fee': result['check']['common_fee'],
        'dedicated_fee': result['check']['dedicated_fee'], 'calls': 0,
        'directions_revealed': len(road.seen) if isinstance(road, DemandRoad) else None,
        'history': algorithm.get('history'), 'candidate_count': algorithm.get('candidate_count'),
        'retention': algorithm.get('candidate_retention'),
        'model_orders': [s.get('details', {}).get('model_distinct_orders') for s in algorithm.get('stages', [])
                         if s['stage'] in ('COLUMN_SELECTION', 'FINAL_POOL_SELECTION')],
        'fragment_count': road.plan_history.fragments if fragments else 0,
        'first_verified': algorithm.get('first_verified_total_wait_seconds'),
        'first_history_match': algorithm.get('first_history_match_total_wait_seconds'),
        'order': args.order, 'assigned_once': checked['all_tasks_retained_once'],
        'peak_rss_native_units': resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        'stages': [{k: s.get(k) for k in ('stage', 'elapsed_seconds', 'total_fee', 'fee_reduction')}
                   | {'reason': (s.get('details') or {}).get('stop_reason'),
                      'fallback': (s.get('details') or {}).get('yield_fallback')}
                   for s in algorithm.get('stages', [])],
    }
    return report


if __name__ == '__main__':
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('input', 'graph', 'proof', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--witness', type=Path)
    parser.add_argument('--mode', choices=('replay', 'inherit', 'fragments', 'cold'), required=True)
    parser.add_argument('--cache', choices=('preload', 'demand'), default='preload')
    parser.add_argument('--order', choices=('default', 'baseline', 'fixed', 'dynamic'), default='default')
    parser.add_argument('--compute', type=int, default=30)
    parser.add_argument('--wall', type=int, default=90)
    parser.add_argument('--seed', type=int, default=19)
    args = parser.parse_args()
    if (args.mode == 'cold') == bool(args.witness):
        parser.error('只有无提示模式禁止传入历史方案，其余模式必须指定历史方案')
    if args.output.exists():
        parser.error('每次运行需指定独立输出文件')
    report = run(args)
    with args.output.open('x') as target:
        json.dump(report, target, indent=2, ensure_ascii=False)
    print(args.output.name, report['verified'],report['total_fee'],report['elapsed'],report['same_source'])
