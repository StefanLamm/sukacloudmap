"""Query budgets and isolation for the group list and planning catalog."""
from contextlib import contextmanager
from datetime import date

from sqlalchemy import event, insert, select

from app.demand_groups import group_catalog
from app.models import Account, DailyDemand, DemandDay, DemandGroup, DemandImport, Store
from app.planning_api import list_groups
from test_demand_groups import create_group, manual
from test_plan_api import new_job, waited
from test_stage3 import warehouse
from test_stage4 import DAY, basis, commit, previewed


@contextmanager
def statements(db):
    # Only count this session. A background job heartbeat can use the same engine.
    connection = db.connection()
    sql = []

    def collect(conn, cursor, statement, parameters, context, executemany):
        sql.append(' '.join(statement.lower().split()))

    event.listen(connection, 'before_cursor_execute', collect)
    try:
        yield sql
    finally:
        event.remove(connection, 'before_cursor_execute', collect)


def test_group_list_keeps_empty_groups_and_independent_counts(basis):
    c, _, _, a, b, _ = basis
    url = '/api/planning/days/' + DAY + '/groups'
    assert c.get(url).json() == {'items': []}
    empty = create_group(c, '空组')
    group = create_group(c, '有订单')
    other = create_group(c, '有订单', '2026-11-12')
    manual(c, other, [{'store_id': a['id'], 'pieces': 700}])
    assert commit(c, previewed(c, [[a['name'], 200, a['code']]])).status_code == 200
    manual(c, group, [{'store_id': a['id'], 'pieces': 1}])
    receipt = manual(c, group, [{'store_id': a['id'], 'pieces': 3}, {'store_id': b['id'], 'pieces': 4}])
    job = waited(c, new_job(c, receipt['snapshot_id'], group_id=group['id']))
    assert job['status'] == 'COMPLETED'
    assert c.post('/api/planning/plans/' + job['plan_id'] + '/restore', json={'expected_head': 1}).status_code == 201
    rows = {r['id']: r for r in c.get(url).json()['items']}
    assert rows == {
        empty['id']: empty,
        group['id']: {**group, 'revision': 2, 'task_count': 2, 'total_pieces': 7, 'snapshot_count': 2, 'plan_count': 2}
    }


def test_large_group_list_uses_one_query_without_loading_source_rows(app, basis):
    _, warehouse_row, *_ = basis
    with app.state.sessions() as db:
        actor = db.scalar(select(Account.id))
        groups = [DemandGroup(id=f'G{i:02}', name=str(i), delivery_date=DAY, created_at=i // 3, updated_by=actor)
                  for i in range(20)]
        db.add_all(reversed(groups))
        db.flush()
        db.execute(insert(Store), [
            dict(id=f's{i}', code=f'large-{i}', name=str(i), warehouse_id=warehouse_row['id'],
                 city='测试市', address='地址', business_open='08:00', business_close='19:00',
                 unload_minutes=5, location_source='test') for i in range(225)])
        for group in groups[:-1]:
            batch = DemandImport(group_id=group.id, delivery_date=DAY, created_by=actor, file_name='test',
                                 file_hash='0' * 64, document='{}', status='COMMITTED')
            db.add(batch)
            db.flush()
            group.latest_import_id = batch.id
            if group is groups[0]:
                db.add(DemandDay(delivery_date=DAY, latest_import_id=batch.id, updated_by=actor))
            db.flush()
            db.execute(insert(DailyDemand), [
                dict(group_id=group.id, delivery_date=DAY, store_id=f's{i}', pieces=100000000,
                     warehouse_id=warehouse_row['id'], source_rows='[]', import_id=batch.id)
                for i in range(225)])
        db.commit()
    with app.state.sessions() as db, statements(db) as sql:
        rows = list_groups(date.fromisoformat(DAY), identity=None, db=db)['items']
    assert [row['id'] for row in rows] == [f'G{i:02}' for i in range(20)]
    assert all((r['task_count'], r['total_pieces']) == (225, 22500000000) for r in rows[:-1])
    assert rows[-1]['total_pieces'] == rows[-1]['task_count'] == 0
    assert len(sql) == 1 and 'source_rows' not in sql[0] and '.content' not in sql[0]


def test_group_catalog_uses_only_its_own_arrangements_and_a_single_store_read(app, basis):
    c, w, _, store, _, truck = basis
    w2 = warehouse(c, 'W02')
    group, untouched = create_group(c, '安排'), create_group(c, '跟随门店')
    deadline = '/api/planning/days/' + DAY + '/stores/' + store['id']
    assert c.put(deadline, json={'expected_revision': 0, 'latest_arrival_at': DAY + 'T12:00:00+08:00'}).status_code == 200
    for revision, value in enumerate([DAY + 'T14:00:00+08:00', None]):
        assert c.put(deadline, params={'group_id': group['id']},
                     json={'expected_revision': revision, 'latest_arrival_at': value}).status_code == 200
    assert c.put('/api/planning/groups/' + group['id'] + '/vehicles/' + truck['id'],
                 json={'expected_revision': 0, 'warehouse_id': w2['id'], 'available': False}).status_code == 200
    with app.state.sessions() as db, statements(db) as sql:
        data = group_catalog(db, DAY, group['id'])
    assert sum('from stores ' in s for s in sql) == 1
    assert sum('from group_arrangements ' in s for s in sql) == 1
    assert not any(table in s for s in sql for table in ('store_days', 'warehouse_days', 'vehicle_days'))
    assert len(sql) <= 8
    row = data['stores'][0]
    assert row['day_revision'] == 2 and row['day_override']
    assert row['latest_arrival_source'] == 'BUSINESS_CLOSE'
    assert row['latest_arrival_at'] == row['business_close_at']
    vehicle = data['vehicles'][0]
    assert vehicle['day_warehouse_id'] == w2['id'] and vehicle['day_warehouse_name'] == w2['name']
    assert vehicle['warehouse_id'] == w['id'] and vehicle['day_available'] is False
    assert [r['store_count'] for r in data['warehouses']] == [2, 0]
    assert data['quotes'][0]['store_count'] == 2
    with app.state.sessions() as db:
        assert group_catalog(db, DAY)['stores'][0]['latest_arrival_at'] == DAY + 'T12:00:00+08:00'
        inherited = group_catalog(db, DAY, untouched['id'])['stores'][0]
        assert inherited['latest_arrival_source'] == 'LEGACY' and not inherited['day_override']
