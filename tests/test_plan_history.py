from copy import deepcopy
from itertools import permutations
from types import SimpleNamespace

import pytest
from app.api import ApiError
from app.plan_history import History, load_history
from app.route_deep import optimize_deep
from app.route_verification import complete
from app.routing_engine import normalize, RoadError, StopSearch
from test_route_columns import problem, plan
from test_route_deep import stub_rounds
from test_stage4 import basis


def example():
    body, road = problem(n=2, cars=1, common='52.50')
    road.matrix['0', '1']['meters'] = 90000
    older = plan(body, road, [('V0', ['0', '1'])])
    newer = plan(body, road, [('V0', ['1', '0'])])
    search = plan(body, road)
    assert [r['total_fee'] for r in [older, newer, search]] == ['100.00', '110.00', '105.00']
    records = {1: older, 2: newer}
    headers = [dict(version=v, total_fee=r['total_fee']) for v, r in records.items()]
    history = History(headers, lambda h: dict(input=body, result=records[h['version']]))
    history.latest_fee, history.latest_result = '110.00', newer
    road.plan_history = history
    return body, road, history, search


@pytest.mark.parametrize('changed,minimum,expected,version', [
    (False, '100.00', '100.00', 1), (True, '110.00', '105.00', None)])
def test_same_snapshot_reprices_all_versions_and_protects_minimum(monkeypatch, changed, minimum, expected, version):
    body, road, history, search = example()
    if changed:
        road.matrix['0', '1']['meters'] = 105000
    stub_rounds(monkeypatch, [search])
    monkeypatch.setattr('app.route_deep._pre_selection_macros', lambda *args: (
        search, {'elapsed_seconds': 0, 'candidate_count': 0}, []))
    monkeypatch.setattr('app.route_deep._post_selection_small_groups', lambda *args: (
        search, {'elapsed_seconds': 0, 'candidate_count': 0}))
    monkeypatch.setattr('app.route_columns.select_portfolio', lambda *args, **kwargs: deepcopy(search))
    result = optimize_deep(body, road, 2, initial_result=history.latest_result, experiments={})
    history.finish(result, 1.)
    report = result['algorithm']['history']
    assert report['verified_min_fee'] == minimum and result['total_fee'] == expected
    assert report['adopted_version'] == version and report['verified'] == report['eligible'] == 2
    assert not report['partial'] and report['delta_latest'] == ('-5.00' if changed else '-10.00')
    assert report['delta_verified'] == ('-5.00' if changed else '0.00')
    assert result['algorithm']['first_history_match_total_wait_seconds'] is not None
    if not changed:
        with pytest.raises(ApiError):
            history.finish(search, 1.)


def test_missing_direction_is_not_a_cheap_plan():
    body, road, history, _ = example()
    segment = road.segment
    def unavailable(v, a, b, at):
        if (a['id'], b['id']) == ('0', '1'):
            raise RoadError('MISSING', '缺少本次道路')
        return segment(v, a, b, at)
    road.segment = unavailable
    history.review(normalize(body), road, lambda: None, lambda r: None, lambda r: None)
    assert history.best['total_fee'] == '110.00'
    assert history.versions[0]['status'] == 'FAILED' and '缺少' in history.versions[0]['reason']
    assert history.versions[1]['status'] == 'VERIFIED'


@pytest.mark.parametrize('field,value', [('delivery_mode','COMMON_ONLY'), ('pieces', 2),
        ('unload_minutes', 30), ('common_unit_price', '120'), ('region_code', '330102')])
def test_cross_snapshot_conditions_do_not_borrow_an_old_price(field, value):
    body, road, history, _ = example()
    changed = deepcopy(body)
    changed['tasks'][0][field] = value
    history.review(normalize(changed), road, lambda: None, pytest.fail, pytest.fail)
    assert not history.best and all(r['status'] == 'SKIPPED' for r in history.versions)


def test_foreign_group_not_read_even_with_valid_snapshot_id():
    job = SimpleNamespace(delivery_date='2026-11-13', group_id='other', snapshot_id='s', created_by='x')
    snapshot = SimpleNamespace(delivery_date=job.delivery_date, group_id='my', id='s')
    history = load_history(None, job, snapshot, {})
    assert not history.headers and history.latest_fee is None


def test_timeout_does_not_claim_a_full_scan():
    body, road, history, _ = example()
    def check():
        if history.best:
            raise StopSearch('TIME_BUDGET')
    with pytest.raises(StopSearch):
        history.review(normalize(body), road, check, lambda r: None, lambda r: None)
    history.finish(history.best, 1.)
    report = history.best['algorithm']['history']
    assert report['partial'] and report['verified'] == 1 and report['skipped'] == 1


def test_cold_small_order_matches_independent_enumeration():
    body, road, *_ = example()
    del road.plan_history
    ids = ['0', '1']
    for i in ids:
        road.matrix['W', i]['meters'] = 100000
    # One physical car. Enumerate the empty route, every subset and every order.
    sequences = [p for size in range(3) for p in permutations(ids, size)]
    def cents(order):
        metres = sum(road.matrix[a, b]['meters'] for a, b in zip(('W', *order), order))
        return metres // 10 + (len(ids) - len(order)) * 5250
    result = optimize_deep(body, road, 1, experiments={})
    assert complete(normalize(body), result)
    assert result['total_fee'] == format(min(map(cents, sequences)) / 100, '.2f')


def test_parked_vehicle_invalidates_only_its_own_version():
    body, road = problem(n=2, cars=2)
    v1 = plan(body, road, [('V0', ['0', '1'])])
    v2 = plan(body, road, [('V1', ['1', '0'])])
    current = deepcopy(body)
    current['vehicles'][0]['available'] = False
    history = History([dict(version=1), dict(version=2)],
                      lambda h: dict(input=body, result=[v1, v2][h['version'] - 1]))
    history.review(normalize(current), road, lambda: None, lambda r: None, pytest.fail)
    assert '车辆' in history.versions[0]['reason']
    assert history.best_version == 2 and history.best['total_fee'] == v2['total_fee']


def test_independent_review_does_not_borrow_stored_metrics_or_other_group(basis, app):
    import json
    from app.models import InputSnapshot
    from app.plan_service import append_version
    from test_route_columns import MatrixRoad
    from test_demand_groups import create_group, manual

    client, warehouse, _, s1, s2, car = basis
    ids = [s1['id'], s2['id']]
    demands = [dict(store_id=i, pieces=1) for i in ids]
    groups = [create_group(client, name) for name in ('a', 'b')]
    snapshots = [manual(client, group, demands)['snapshot_id'] for group in groups]
    matrix = {(warehouse['id'], i): {'meters': 20000, 'seconds': 60} for i in ids}
    matrix[tuple(ids)] = {'meters': 30000, 'seconds': 60}
    matrix[tuple(reversed(ids))] = {'meters': 35000, 'seconds': 60}
    road = MatrixRoad(matrix)
    with app.state.sessions() as db:
        snap, other = [db.get(InputSnapshot, i) for i in snapshots]
        body = json.loads(snap.content)
        for current, sequence in [(snap, ids), (snap, ids[::-1]), (other, ids)]:
            source = plan(json.loads(current.content), road, [(car['id'], sequence)])
            append_version(db, current, source, snap.created_by, snap.created_by_name)
        db.commit()
        job = SimpleNamespace(created_by=snap.created_by, delivery_date=snap.delivery_date,
                              group_id=snap.group_id, snapshot_id=snap.id)
        history = load_history(db, job, snap, body)
        job.created_by = 'missing'
        assert not load_history(db, job, snap, body).headers
    assert history.latest_fee == '110.00' and history.latest_version == 2
    assert [h['version'] for h in history.headers] == [1, 2]
    history.review(normalize(body), road, lambda: None, lambda r: None, pytest.fail)
    assert history.best_version == 1 and history.best['total_fee'] == '100.00'
    assert all(r['status'] == 'VERIFIED' for r in history.versions)


def test_cross_snapshot_changes_report_book_difference_only():
    from app.plan_history import _changes
    body, road, history, _ = example()
    changed = deepcopy(body)
    changed['tasks'][0].update(pieces=2, common_unit_price='2.50')
    history.latest_same_snapshot = False
    history.latest_changes = list(_changes(normalize(changed), normalize(body)))
    history.review(normalize(changed), road, lambda: None, pytest.fail, pytest.fail)
    revised = plan(changed, road)
    history.finish(revised, 1.)
    report = revised['algorithm']['history']
    assert report['latest_input_changes'] == ['订单件数或出货仓变化', '报价或区域附加费变化']
    assert report['saved_fee_difference'] == '-52.50'
    assert report['delta_latest'] is report['delta_latest_verified'] is report['delta_verified'] is None


def test_repriced_latest_is_separate_from_saved_fee():
    body, road, history, _ = example()
    road.matrix['1','0']['meters'] = 120000
    history.review(normalize(body), road, lambda: None, lambda row: None, pytest.fail)
    history.finish(history.best, 1.)
    report = history.best['algorithm']['history']
    assert report['latest_verified_fee'] == '130.00'
    assert report['saved_fee_difference'] == '-10.00' and report['delta_latest_verified'] == '-30.00'


def test_incomplete_reference_export_shows_only_subtotal():
    from io import BytesIO
    from openpyxl import load_workbook
    from app.plan_export import export_xlsx
    body, road = problem(n=2, cars=1, capacity=1, common=None)
    for t in body['tasks']:
        t.update(code=t['id'], name=t['id'])
    result = plan(body, road, [('V0',['0'])])
    result['road_source'] = 'DRIVING'
    doc = dict(input=body, result=result, delivery_date=body['delivery_date'], version=1,
               id='p', status='DRAFT', content_hash='example', input_hash='example',
               snapshot_id='s', input_changed=False)
    wb = load_workbook(BytesIO(export_xlsx(doc)))
    summary = dict(wb['版本与汇总'].values)
    assert summary['已核算小计（元，费用不完整）'] == '10.00'
    assert '驾车参考费用（元）' not in summary and '总费用（元）' not in summary
