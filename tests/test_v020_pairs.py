"""Synthetic records only. No actual acceptance data is read or reported."""
import pytest

from scripts.summarize_v020_pairs import LOCKED, report, schedule
from test_v019_pairs import pair


def sample(n=5, seeds=3, **changes):
    rows = []
    for day in range(1, n+1):
        for seed in range(seeds):
            for row in pair(f'{day}-{seed}', day=f'2026-10-{day:02}', seed=str(seed)):
                row.update(独立需求指纹=f'demand-{day}', 实验条件='无提示')
                row.update(changes)
                rows.append(row)
    return rows


def registered(rows):
    plan = schedule([{k: row[k] for k in LOCKED} for row in rows])
    positions = {r['运行编号']: r['计划顺序'] for r in plan}
    for row in rows:
        row['实际顺序'] = positions[row['运行编号']]
    return plan


def first(plan, rows, **options):
    return report(plan, rows, **options)['分组'][0]['分档'][0]


def test_interleave_per_tier_and_registered_denominators():
    rows = sample()
    plan = registered(rows)
    assert [r['旧版或新版'] for r in plan[:4]] == ['旧版', '新版', '新版', '旧版']
    assert first(plan, rows)['结论'] == '待验收'
    data = first(plan, rows[::-1], unseen=True)
    assert data['结论'].startswith('表内指标通过') and data['节省合计元'] == '30.00'
    assert data['双方均成功'] == 15 and len(data['计划配送日与种子']) == 5
    rows[0]['实际顺序'] = '2'
    data = first(plan, rows[:-2], unseen=True)
    assert data['计划配对数'] == 15 and data['严格配对数'] == 13
    assert data['节省合计元'] == '26.00' and data['新版']['按时率'] == '86.67%'
    assert data['结论'] == '待验收'


@pytest.mark.parametrize('case', ['repeat', 'drift', 'seed', 'tier', 'batch', 'absent', 'extra'])
def test_guard_unseen_independence_and_no_mixed_builds(case):
    rows = sample()
    for row in rows:
        if case == 'repeat':
            row['独立需求指纹'] = 'same'
        if case == 'drift' and row['配对编号'] == '1-1':
            row['输入指纹'] = 'changed'
        if case == 'seed' and row['随机种子'] == '2':
            row['随机种子'] = '01'
        if case == 'tier':
            row['计算上限秒'] = '3'
        if case == 'batch' and row['运行编号'] == '1-0新版':
            row['提交与补丁标识'] = 'another'
    plan = registered(rows)
    if case == 'absent':
        rows.clear()
    if case == 'extra':
        rows.append({**rows[0], '运行编号': 'rerun'})
    data = report(plan, rows, unseen=True)
    assert all(group['分档'][0]['结论'] == '待验收' for group in data['分组'])


def test_failures_rises_and_observational_live_runs():
    rows = sample(1, 4)
    plan = registered(rows)
    rows[1].update(整单元='102', 共配元='102')
    rows[3].update(成功按时发布='否', 终止原因='WALL_BUDGET', 异常说明='deadline')
    rows[4].update(成功按时发布='否', 终止原因='stopped')
    rows[6].update(成功按时发布='否', 终止原因='stopped')
    rows[7].update(成功按时发布='否', 终止原因='stopped')
    data = first(plan, rows)
    assert [data[k] for k in ['双方均成功', '仅新版成功', '仅旧版成功', '双方均失败']] == [1]*4
    assert data['新版']['超时数'] == 1 and data['升费明细'][0]['升费元'] == '2.00'
    assert data['节省合计元'] == '-2.00'
    live = sample(1, 1, 道路来源='实时')
    live[0].update(成功按时发布='否', 终止原因='TIMEOUT')
    observed = first(registered(live), live)
    assert not observed['严格配对数'] and observed['实际运行明细'][0]['超时']
    assert observed['节省合计元'] is None


def test_only_identical_problem_gets_threshold_denominators_including_missing_pairs():
    rows = sample(1, 3)
    plan = registered(rows)
    label = '达到22199.99元及以下'
    assert first(plan, rows)['新版'][label] is None
    rows[1].update(整单元='22324.80', 共配元='22324.80')
    ref = ('input2026-10-01', 'graph', 'pricing')
    data = first(plan, rows[:-2], reference=ref, unseen=True)
    assert data['新版'][label] == dict(次数=1, 总次数=3, 比例='33.33%')
    assert data['新版']['达到22324.80元及以下']['次数'] == 2
    assert data['结论'] == '待验收'


def test_plan_requires_metadata_and_preserves_known_result_boundary():
    rows = sample(1, 1)
    with pytest.raises(ValueError, match='不能含结果'):
        schedule(rows)
    plan = registered(rows)
    with pytest.raises(ValueError, match='顺序'):
        report(plan[::-1], rows)
    rows[0]['车队指纹'] = 'other'
    assert not first(plan, rows)['严格配对数']
    assert report([], [])['计划配对数'] == 0


def test_csv_cli_round_trip_and_exact_deadline(tmp_path):
    import csv
    import json
    from pathlib import Path
    import subprocess
    import sys
    tool = Path(__file__).resolve().parents[1] / 'scripts/summarize_v020_pairs.py'
    rows = sample(1, 2)
    def write(name, fields):
        path = tmp_path / name
        with path.open('w', encoding='utf-8-sig', newline='') as stream:
            writer = csv.DictWriter(stream, fieldnames=fields, extrasaction='ignore')
            writer.writeheader()
            writer.writerows(rows)
        return path
    source = write('registration.csv', LOCKED)
    plan = tmp_path / 'plan.csv'
    plan.write_bytes(subprocess.check_output([sys.executable, tool, 'schedule', source]))
    registered(rows)
    rows[0]['受理至落库秒'] = '2800'
    result = write('result.csv', list(rows[0]))
    data = json.loads(subprocess.check_output([sys.executable, tool, 'report', plan, result]))
    tier = data['分组'][0]['分档'][0]
    assert tier['严格配对数'] == 2 and tier['实际超时数'] == 1
    assert tier['仅新版成功'] == 1 and tier['旧版']['超时数'] == 1
