"""Replay a frozen standalone subset and search it from scratch, with no HTTP."""
import argparse
from contextlib import closing
from decimal import Decimal
import json
from pathlib import Path
from time import monotonic


def main():
    from app.planning_content import content_hash
    from app.route_deep import optimize_deep, baseline_result
    from app.route_joint_reoptimization import reoptimize_joint_routes
    from app.route_search import JointSearch
    from app.routing_engine import assemble, evaluate_route, normalize
    from app.source_provenance import app_source_inventory
    from scripts.benchmark_algorithms import FrozenEvidenceRoad, independent_audit, private_json

    parser = argparse.ArgumentParser()
    for name in ('diagnosis', 'graph', 'output'):
        parser.add_argument('--' + name, type=Path, required=True)
    parser.add_argument('--seconds', type=int, default=30)
    parser.add_argument('--seed', type=int, default=37)
    args = parser.parse_args()
    if args.output.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error('Private output must be outside the source tree')
    read = lambda name: json.loads((args.diagnosis / name).read_text())
    report = read('prefix-barrier-v1/report.json')
    reference = read('freeze-v1/rebound-0.json')
    body = read('known-off-hints-v1/input.json')
    if content_hash(reference) != report['reference_hash'] or content_hash(body) != report['input_hash']:
        raise ValueError('Reference/input mismatch')
    target, = [r for r in report['routes'] if r['reference_stops'] == 21]
    route = reference['routes'][target['reference_route_index']]
    order = route['task_ids']
    subset = set(order)
    if len(subset) != len(order) or len(order) != 21:
        raise ValueError('Unexpected reference coverage')
    # Hold exactly the original car and stores fixed. No historical sequence,
    # routes, candidates or hints in either search. Sort by opaque identities.
    body = {k: body[k] for k in ('delivery_date', 'warehouses', 'stores', 'vehicles', 'tasks')}
    body['vehicles'] = [v for v in body['vehicles'] if v['id'] == route['vehicle_id']]
    for name, key in (('tasks', 'store_id'), ('stores', 'id')):
        body[name] = sorted((t for t in body[name] if t[key] in subset), key=lambda r: r[key])
    data = normalize(body)
    if len(data['tasks']) != 21 or len(data['vehicles']) != 1:
        raise ValueError('Incomplete subset')
    args.output.mkdir(mode=0o700, parents=True, exist_ok=False)
    info = {'original_input_hash': report['input_hash'], 'reference_hash': report['reference_hash'],
            'graph_hash': report['graph_hash'], 'subset_hash': content_hash(body), 'seed': args.seed,
            'scope': 'STANDALONE_PRELOADED_FROZEN_DRIVING_REFERENCE', 'external_calls': 0,
            'source_hash_at_start': app_source_inventory()['app_source_hash']}
    private_json(args.output / 'subset.json', body)
    def fresh():
        road = FrozenEvidenceRoad(args.graph)
        if road.graph_hash != report['graph_hash']:
            road.close()
            raise ValueError('Graph mismatch')
        road.route_seed_samples.clear()
        return road
    def verify(candidate, road):
        audit = independent_audit(data, candidate, road)
        if not audit['valid'] or road.stats()['calls']:
            raise ValueError('Independent audit failed')
        return audit
    with closing(fresh()) as road:
        baseline = baseline_result(data)
        verify(baseline, road)
        info['all_common'] = baseline['total_fee']
        prefixes = []
        started = monotonic()
        for n in range(1, 22):
            ids = order[:n]
            row = evaluate_route(data, route['vehicle_id'], ids, road)
            result = assemble(data, [row], subset - set(ids), set())
            audit = verify(result, road)
            alternative = Decimal(baseline['total_fee']) - Decimal(audit['common_fee'])
            expected = target['prefixes'][n - 1]
            matches = (Decimal(row['fee']) == Decimal(expected['actual_route_fee'])
                       and alternative == Decimal(expected['covered_optional_common_fee'])
                       and row['meters'] == expected['meters'] and row['seconds'] == expected['travel_seconds'])
            prefixes.append(dict(n=n, dedicated=row['fee'], common=str(alternative), matches=matches,
                                 profitable=Decimal(row['fee']) < alternative, audit=audit))
        info['replay'] = dict(seconds=monotonic() - started, prefixes=prefixes,
                              all_match=all(p['matches'] for p in prefixes))
        private_json(args.output / 'given.json', result)
        private_json(args.output / 'report.json', info)
        print('given', info['replay']['all_match'], result['total_fee'], flush=True)
    for name in ('growth', 'deep'):
        with closing(fresh()) as road:
            started = monotonic()
            if name == 'growth':
                search = JointSearch(data, road, args.seconds, args.seed, lambda: False)
                search.setup_fleet()
                details = reoptimize_joint_routes(search, native=False)
                result = search.best
            else:
                result = optimize_deep(body, road, args.seconds, args.seed,
                                       initial_result=None, wall_budget_seconds=args.seconds)
                details = result['algorithm']['experiments']
            elapsed = monotonic() - started
            audit = verify(result, road)
            info[name] = dict(elapsed_seconds=elapsed, requested_seconds=args.seconds,
                              supplied_solution=False, historical_hints=False, audit=audit, details=details,
                              equals_reference_order=any(r['task_ids'] == order for r in result['routes']))
            info['source_hash_at_end'] = app_source_inventory()['app_source_hash']
            private_json(args.output / (name + '.json'), result)
            private_json(args.output / 'report.json', info)
            print(name, elapsed, result['total_fee'], audit['dedicated_tasks'], audit['common_tasks'], flush=True)


if __name__ == '__main__':
    main()
