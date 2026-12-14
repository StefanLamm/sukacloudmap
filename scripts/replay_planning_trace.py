"""Reprice a private test trace on its own directed metrics, without geometry or HTTP."""
import argparse
from decimal import Decimal
import gzip
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from app.planning_content import content_hash
from app.road_service import DrivingRoad
from app.route_metrics import evaluate_candidate
from app.routing_engine import common_fee, normalize


def replay_metrics(body, trace):
    data = normalize(body)
    tasks = sorted(data['tasks'])
    cars = sorted(data['vehicles'])
    pool, measures = set(), {}
    admitted = evicted = filtered = 0
    final = end = None
    with gzip.open(trace, 'rt') as stream:
        header = json.loads(next(stream, '{}'))
        if header != dict(event='snapshot', schema=1, input_hash=content_hash(body)):
            raise ValueError('快照指纹或格式不一致')
        for line in stream:
            event = json.loads(line)
            kind = event['event']
            if end:
                raise ValueError('归档结尾存在多余记录')
            if kind == 'pool' and final is None:
                for key in event['evicted']:
                    pool.remove(tuple(key))
                pool.update(map(tuple, event['admitted']))
                admitted += len(event['admitted'])
                evicted += len(event['evicted'])
                filtered += len(event['filtered'])
            elif kind == 'final' and final is None:
                final = event
            elif kind == 'direction' and final:
                key = event['provider_key']
                if key in measures or not event['evidence_hash']:
                    raise ValueError('方向重复或缺少回执摘要')
                measures[key] = event
            elif kind == 'end' and final:
                end = event
            else:
                raise ValueError('未知事件或记录顺序不正确')
    if not end or end['truncated'] or end['directions'] != len(measures):
        raise ValueError('归档未完成或已截断，不能复算')

    provider = final.get('road_provider', 'AMAP')
    if provider not in ('AMAP', 'BAIDU', 'TENCENT'):
        raise ValueError('不支持的算路来源')

    class Road:
        @staticmethod
        def known_segment(origin, destination):
            return measures.get(content_hash(DrivingRoad.reference_request(origin, destination, provider=provider)))

    used, covered = set(), set()
    total = Decimal(0)
    for row in final['routes']:
        if (len(row) < 2 or any(type(i) is not int or i < 0 for i in row)
                or row[0] >= len(cars) or max(row[1:]) >= len(tasks)):
            raise ValueError('选线索引无效')
        vehicle, ids = cars[row[0]], [tasks[i] for i in row[1:]]
        if vehicle in used or len(ids) != len(set(ids)) or covered.intersection(ids):
            raise ValueError('选线重复使用车辆或门店')
        result = evaluate_candidate(data, vehicle, ids, Road())
        if not result or result['errors'] or result['fee'] is None:
            raise ValueError('缺少适用方向或线路不可行')
        used.add(vehicle)
        covered.update(ids)
        total += Decimal(result['fee'])
    for i in set(tasks) - covered:
        task = data['tasks'][i]
        fee = common_fee(task['pieces'], task['common_unit_price'])
        if fee is None:
            raise ValueError('缺少必送门店')
        total += Decimal(fee)
    amount = format(total, '.2f')
    if content_hash(amount) != final['fee_hash']:
        raise ValueError('复算金额与当轮记录不一致')
    return dict(scope='OFFLINE_METRICS_ONLY', confirmable=False, directions=len(measures),
                admitted=admitted, evicted=evicted, filtered=filtered, retained=len(pool),
                selected=len(used), from_last_pool=sum(tuple(row) in pool for row in final['routes']),
                dedicated=len(covered), common=len(tasks)-len(covered), total_fee=amount)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--input', required=True, type=Path)
    parser.add_argument('--trace', required=True, type=Path)
    args = parser.parse_args()
    print(json.dumps(replay_metrics(json.loads(args.input.read_bytes()), args.trace), ensure_ascii=False))
