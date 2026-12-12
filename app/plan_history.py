"""Job-scoped historical recipes. A stored price is never an incumbent."""
from collections import Counter
from decimal import Decimal
import time

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.exc import NoResultFound

from app.api import ApiError
from app.models import Account, InputSnapshot, PlanVersion
from app.plan_queries import verified_body
from app.planning_content import content_hash
from app.road_service import DrivingRoad, TruckRoad, PROFILE
from app.route_verification import complete, recipe, replay, result_rank
from app.routing_engine import normalize


def _changes(current, prior, dispatched=None):
    """Compare normalized business fields, ignoring descriptions and audit metadata."""
    if current['delivery_date'] != prior['delivery_date']:
        yield '配送日发生变化'
    for group, fields, reason in (
        ('warehouses', ('longitude', 'latitude', 'crs', 'earliest_departure_at'), '仓库位置或发车时间变化'),
        ('vehicles', ('warehouse_id', 'max_pieces', 'available', *PROFILE), '当日可用车辆、容量或车型变化'),
        ('tasks', ('pieces', 'warehouse_id'), '订单件数或出货仓变化'),
        ('tasks', ('delivery_mode',), '门店配送方式变化'),
        ('tasks', ('quote', 'common_unit_price', 'province', 'city', 'district', 'region', 'region_code'), '报价或区域附加费变化'),
        ('tasks', ('longitude', 'latitude', 'crs', 'open_at', 'close_at', 'latest_arrival_at',
                   'unload_minutes'), '门店坐标、时窗或卸货时长变化'),
    ):
        left, right = current[group], prior[group]
        # A vehicle taken out of service invalidates its own old routes.
        # An unused spare cannot invalidate a different, still runnable order.
        ids = dispatched if group == 'vehicles' and dispatched is not None else left.keys() | right.keys()
        if any(i not in left or i not in right or any(
                left[i].get(key) != right[i].get(key) for key in fields) for i in ids):
            yield reason


def _diff(current, prior, dispatched=None):
    return next(_changes(current, prior, dispatched), None)


def _compatible_parts(data, old, routes):
    for route in routes:
        vehicle = route['vehicle_id']
        ids = route['task_ids']
        if not ids or len(set(ids)) != len(ids):
            continue
        if vehicle not in data['vehicles'] or vehicle not in old['vehicles']:
            continue
        car = data['vehicles'][vehicle]
        if not car['available'] or any(i not in data['tasks'] or i not in old['tasks'] for i in ids):
            continue
        if any(data['tasks'][i]['signature'] is None for i in ids):
            continue
        def subset(source):
            return {**source, 'tasks': {i: source['tasks'][i] for i in ids},
                    'vehicles': {vehicle: source['vehicles'][vehicle]}}
        if not _diff(subset(data), subset(old)):
            yield route


def _identity(result):
    return tuple(sorted((r['vehicle_id'], tuple(r['task_ids'])) for r in result['routes']))


def _fee_delta(current, previous):
    return None if previous is None else format(Decimal(current) - Decimal(previous), '.2f')


def _check_body(doc, header, input_hash):
    if (doc['snapshot_id'] != header['snapshot_id'] or doc['input_hash'] != input_hash
            or content_hash(doc['input']) != input_hash):
        raise ValueError('input binding')
    return doc['result']


def load_history(db, job, snapshot, body):
    """Read only the index and latest comparison here. Never hold a DB reader during routing."""
    from app.plan_queries import history_candidates
    day, group, actor = job.delivery_date, job.group_id, job.created_by
    if ((day, group, job.snapshot_id) != (snapshot.delivery_date, snapshot.group_id, snapshot.id)
            or db.scalar(select(Account.id).where(Account.id == actor, Account.active.is_(True),
                                                   Account.deleted_at.is_(None))) is None):
        return History([], None)
    if content_hash(body) != snapshot.content_hash:
        raise ApiError(500, 'PLAN_INTEGRITY', '历史复核使用的冻结输入不一致。')
    headers = history_candidates(db, day, group, snapshot.id)
    engine = db.get_bind()
    def read(header):
        with Session(engine) as reader:
            row = reader.execute(select(PlanVersion, InputSnapshot.content_hash)
                .join(InputSnapshot, InputSnapshot.id == PlanVersion.snapshot_id)
                .where(PlanVersion.id == header['id'], PlanVersion.version == header['version'],
                       PlanVersion.delivery_date == day, PlanVersion.group_id == group,
                       PlanVersion.content_hash == header['content_hash'],
                       InputSnapshot.delivery_date == day, InputSnapshot.group_id == group)).one()
            doc = verified_body(row[0])
            _check_body(doc, header, row[1])
            return doc
    history = History(headers, read)
    latest = max(headers, key=lambda h: h['version'], default=None)
    if latest:
        history.latest_same_snapshot = latest['snapshot_id'] == snapshot.id
    if latest and not latest.get('integrity_error'):
        try:
            doc = read(latest)
            result = doc['result']
            if not history.latest_same_snapshot:
                history.latest_changes = list(_changes(normalize(body), normalize(doc['input'])))
            if (not latest.get('unassigned_count') and not latest.get('blocking_issue_count')
                    and result.get('fees_complete') and 'total_fee' in result
                    and {'dedicated_fee', 'common_fee'} <= result['check'].keys()):
                history.latest_fee = result['total_fee']
                if latest['snapshot_id'] == snapshot.id:
                    history.latest_result = result
        except (ApiError, ValueError, TypeError, AttributeError, NoResultFound, LookupError):
            latest['integrity_error'] = True
    return history


class History:
    def __init__(self, headers, read):
        self.headers = headers
        self.read = read
        self.latest_version = max((h['version'] for h in headers), default=None)
        self.latest_fee = self.latest_result = None
        self.latest_same_snapshot = None
        self.latest_changes = []
        self.best = self.best_version = None
        self.versions = [
            {'version': h['version'], 'saved_fee': (None if h.get('unassigned_count') or h.get('blocking_issue_count')
                                                   or h.get('integrity_error') else h.get('total_fee')),
             'verified_fee': None,
             'status': 'SKIPPED', 'reason': '复核时间不足或任务提前停止'}
            for h in headers]
        self.fragments = 0
        self.first_verified = self.first_match = None
        self._checked = []

    def record_verified(self, result):
        fee = Decimal(result['total_fee'])
        if self._checked and self._checked[-1][0] <= fee:
            return
        instant = time.monotonic()
        self.first_verified = self.first_verified or instant
        self._checked.append((fee, instant))

    def review(self, data, road, control, keep, observe):
        # Always check every eligible version within the reserved window.
        # Neither a more expensive saved price nor a failed predecessor stops review.
        for header, item in zip(self.headers, self.versions):
            control()
            if header.get('integrity_error'):
                item.update(reason='正文或关联快照未通过完整性检查')
                continue
            if header.get('unassigned_count') or header.get('blocking_issue_count'):
                item.update(reason='历史方案未完整覆盖或存在约束冲突')
                continue
            try:
                doc = self.read(header)
                source = doc['result']
                old = normalize(doc['input'])
                draft = recipe(source)
                difference = _diff(data, old, {r['vehicle_id'] for r in draft['routes']})
                if difference:
                    for spec in _compatible_parts(data, old, draft['routes']):
                        control()
                        observe(spec)
                        self.fragments += 1
                    item.update(reason=difference + '，不沿用整单')
                    continue
                if source['routes']:
                    expected = ('DRIVING' if isinstance(road, DrivingRoad) else
                                'LIVE' if isinstance(road, TruckRoad) else road.stats().get('source'))
                    if expected and source.get('road_source') != expected:
                        item.update(reason='道路来源或适用口径变化')
                        continue
                ids = [i for r in draft['routes'] for i in r['task_ids']] + draft['common_ids']
                cars = [r['vehicle_id'] for r in draft['routes']]
                if (source.get('unassigned') or not source.get('fees_complete')
                        or len(set(cars)) != len(cars) or Counter(ids) != Counter(data['tasks'].keys())):
                    item.update(reason='历史方案重复派车、漏店或费用不完整')
                    continue
                item.update(status='FAILED', reason='复核中断，未计入最低价')
                candidate = replay(data, draft, road, control)
                control()
                if not complete(data, candidate, control):
                    issue = next((i for i in candidate['check']['issues']
                                  if i['code'] != 'DRIVING_REFERENCE'), None)
                    item.update(reason=issue['message'] if issue else '未通过整单独立复核')
                    continue
                fee = candidate['total_fee']
                self.record_verified(candidate)
                item.update(status='VERIFIED', verified_fee=fee, reason=(
                    '已按本次道路与报价重新核算，费用变化' if fee != item['saved_fee'] else '本次整单复核通过'))
                if self.best is None or result_rank(candidate) < result_rank(self.best):
                    self.best, self.best_version = candidate, item['version']
                    self.first_match = next(t for cost, t in self._checked if cost <= Decimal(fee))
                keep(candidate)
            except (ApiError, ValueError, ArithmeticError, TypeError, AttributeError, NoResultFound, LookupError) as exc:
                # A malformed old body or missing direction must not lose the next recipe.
                item.update(reason='缺少本次道路或历史记录不完整' if isinstance(exc, LookupError)
                            else '正文、关联快照或计价字段无效')

    def finish(self, result, total_wait):
        counts = Counter(item['status'] for item in self.versions)
        current = result['total_fee']
        minimum = self.best['total_fee'] if self.best is not None else None
        if minimum is not None and Decimal(current) > Decimal(minimum):
            raise ApiError(422, 'HISTORY_COST_REBOUND', '最终方案高于本次已复核历史最低价，未保存升费版本。')
        adopted = self.best_version if self.best is not None and _identity(self.best) == _identity(result) else None
        for item in self.versions:
            if item['status'] == 'VERIFIED' and item['version'] != adopted:
                item['reason'] += '，另有更低费用方案' if Decimal(item['verified_fee']) > Decimal(current) else '，同价选用其他线路'
        algorithm = result.setdefault('algorithm', {})
        instant = time.monotonic()
        def elapsed(when):
            return round(max(0., total_wait - (instant - when)), 6)
        first = algorithm.get('first_complete_total_wait_seconds') or 0.
        verified = max(first, elapsed(self.first_verified or instant))
        algorithm['first_verified_total_wait_seconds'] = verified
        algorithm['first_history_match_total_wait_seconds'] = max(verified, elapsed(self.first_match)) if self.first_match else None
        latest_verified = next((item['verified_fee'] for item in self.versions
                                if item['version'] == self.latest_version and item['status'] == 'VERIFIED'), None)
        algorithm['history'] = {
            'latest_version': self.latest_version, 'latest_fee': self.latest_fee,
            'latest_same_snapshot': self.latest_same_snapshot,
            'latest_input_changes': self.latest_changes,
            'latest_verified_fee': latest_verified,
            'delta_latest_verified': _fee_delta(current, latest_verified),
            'saved_fee_difference': _fee_delta(current, self.latest_fee),
            'verified_min_fee': minimum, 'verified_min_version': self.best_version,
            'current_fee': current, 'adopted_version': adopted,
            'delta_latest': (_fee_delta(current, self.latest_fee) if self.latest_same_snapshot is not False else None),
            'delta_verified': _fee_delta(current, minimum),
            'eligible': len(self.versions), 'submitted': counts['VERIFIED'] + counts['FAILED'],
            'verified': counts['VERIFIED'], 'skipped': counts['SKIPPED'], 'failed': counts['FAILED'],
            'partial': counts['VERIFIED'] != len(self.versions), 'compatible_fragments': self.fragments,
            'versions': self.versions,
        }
