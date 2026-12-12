"""只读配对验收。先用 schedule 生成交错清单，再用 report 核对实际运行记录。"""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import csv
from datetime import date
import json
from pathlib import Path
import sys

if __package__:
    from . import summarize_v019_pairs as base
else:
    import summarize_v019_pairs as base


BUDGETS = dict(zip(base.TIERS, (1000, 2000, 3000)))
LOCKED = ['配对编号', '运行编号', '旧版或新版', '提交与补丁标识', '实验开关', '实验条件', '独立需求指纹', *base.SHARED]
GROUP = ['实验条件', '道路来源', '缓存初态', '是否注入历史提示', '机器与核心上限']
DAILY = ['独立需求指纹', '脱敏分组', '输入指纹', '道路图指纹', '计价规则', '车队指纹']


def _rows(records):
    for index, record in enumerate(records, 2):
        if None in record:
            raise ValueError(f'第 {index} 行存在多余列')
        row = {key: (value or '').strip() for key, value in record.items()}
        row['档位'] = row.get('档位', '').removesuffix('规划')
        yield row


def _group(old, new):
    return tuple(old[k] for k in GROUP) + (old['提交与补丁标识'], new['提交与补丁标识'],
                                            old['实验开关'], new['实验开关'])


def schedule(records):
    """Preserve pair registration order within each cohort, alternating AB/BA."""
    pairs = defaultdict(list)
    runs = set()
    for row in _rows(records):
        missing = [key for key in LOCKED if not row.get(key)]
        if missing:
            raise ValueError('计划缺少 ' + '、'.join(missing))
        if row['运行编号'] in runs:
            raise ValueError('计划运行编号重复')
        if any(row.get(k) for k in ('整单元', '成功按时发布', '实际顺序', '受理至落库秒')):
            raise ValueError('须在运行前登记，计划不能含结果')
        pairs[row['配对编号']].append(row)
        runs.add(row['运行编号'])
    cohorts = defaultdict(list)
    for pid, rows in pairs.items():
        if Counter(r['旧版或新版'] for r in rows) != Counter(base.SIDES):
            raise ValueError(f'{pid} 须登记旧版和新版各一次')
        old, new = sorted(rows, key=lambda r: r['旧版或新版'] != '旧版')
        if any(old[k] != new[k] for k in [*base.SHARED, '实验条件', '独立需求指纹']):
            raise ValueError(f'{pid} 配对条件不一致')
        if old['提交与补丁标识'] == new['提交与补丁标识'] and old['实验开关'] == new['实验开关']:
            raise ValueError(f'{pid} 未区分版本或实验开关')
        if old['档位'] not in BUDGETS or date.fromisoformat(old['配送日']).isoformat() != old['配送日']:
            raise ValueError(f'{pid} 档位或日期无效')
        if old['是否注入历史提示'].lower() not in base.YES | base.NO:
            raise ValueError(f'{pid} 历史提示条件不明')
        if base.number(old, '随机种子', '数') > 2147483647:
            raise ValueError(f'{pid} 种子超出范围')
        cohorts[_group(old, new), old['档位']].append((old, new))
    planned = []
    for cohort in cohorts.values():
        for index, sides in enumerate(cohort):
            for row in (sides[::-1] if index % 2 else sides):
                planned.append({'计划顺序': str(len(planned) + 1), **{k: row[k] for k in LOCKED}})
    return planned


def _sample(pairs):
    dates = defaultdict(set)
    inputs = defaultdict(set)
    reasons = []
    for pid, planned in pairs:
        old = planned[0]
        day = old['配送日']
        seed = base.number(old, '随机种子', '数')
        if seed in dates[day]:
            reasons.append(f'{pid} 同日种子重复')
        dates[day].add(seed)
        inputs[day].add(tuple(old[k] for k in DAILY))
        budget = BUDGETS[old['档位']]
        if (base.number(old, '计算上限秒'), base.number(old, '总等待上限秒')) != (budget, budget + 1800):
            reasons.append(f'{pid} 不属于正式档位预算')
    if any(len(values) != 1 for values in inputs.values()):
        reasons.append('同日种子间输入、车队、报价或道路不一致')
    if len({rows[0]['独立需求指纹'] for _, rows in pairs}) != len(dates):
        reasons.append('独立需求指纹跨日重复或同日不一致')
    return {day: sorted(seeds) for day, seeds in sorted(dates.items())}, reasons


def report(plan, records, *, unseen=False, reference=None):
    locked = list(_rows(plan))
    canonical = schedule(locked)
    if canonical != locked:
        raise ValueError('预登记清单顺序或列与交错计划不符')
    results = defaultdict(list)
    actual = list(_rows(records))
    for row in actual:
        # Match the publication gate: reaching the exact deadline is too late.
        try:
            elapsed = base.number(row, '受理至落库秒')
            if elapsed is not None and elapsed == base.number(row, '总等待上限秒'):
                row['终止原因'] = (row.get('终止原因', '') + ' WALL_BUDGET').strip()
        except ValueError:
            pass  # base.assess reports malformed numbers in the run ledger.
        results[row.get('运行编号')].append(row)
    runs = Counter(row.get('运行编号') for row in actual)
    expected = {row['运行编号'] for row in locked}
    extra = [key or '缺号' for key in results if key not in expected]
    groups = defaultdict(lambda: defaultdict(list))
    for i in range(0, len(locked), 2):
        sides = sorted(locked[i:i+2], key=lambda r: r['旧版或新版'] != '旧版')
        old, new = sides
        matched = bool(reference and tuple(old[k] for k in base.REFERENCE) == tuple(reference))
        groups[_group(old, new), matched][old['档位']].append((old['配对编号'], sides))
    output = []
    for (key, matched), by_tier in groups.items():
        tiers = []
        for tier in base.TIERS:
            slots = by_tier[tier]
            days, pending = _sample(slots)
            pairs, ledger = [], []
            for pid, sides in slots:
                rows, errors = [], []
                for slot in sides:
                    run = slot['运行编号']
                    found = results.get(run, [])
                    if len(found) != 1:
                        errors.append(f'{run} 缺失或重复')
                    for row in found:
                        assessed = base.assess(row)
                        ledger.append(dict(配对编号=pid, 运行编号=run, 版本=slot['旧版或新版'],
                                           计划顺序=slot['计划顺序'], 实际顺序=row.get('实际顺序'),
                                           按时成功=assessed['success'], 超时=assessed['timeout'],
                                           终止原因=assessed['reason'], 问题=assessed['issues']))
                        if any(row.get(k) != slot[k] for k in LOCKED):
                            errors.append(f'{run} 与预登记条件不符')
                        if row.get('实际顺序') != slot['计划顺序']:
                            errors.append(f'{run} 未按预登记顺序交错执行')
                        if not assessed['success'] and not assessed['reason']:
                            pending.append(f'{run} 缺少失败原因')
                    rows.extend(found)
                if not errors:
                    errors.extend(base.validate(rows, runs))
                pairs.append((pid, rows, errors))
            data = base.summarize_tier(tier, pairs, unseen and not matched)
            data.update(计划配送日与种子=days, 实际运行明细=ledger,
                        实际运行数=len(ledger), 实际超时数=sum(item['超时'] for item in ledger))
            if extra:
                pending.append('存在未登记运行，须核查是否重跑')
            if pending:
                data['待补'].extend(pending)
                data['结论'] = '待验收'
            for index, side in enumerate(base.SIDES):
                for cents in (2232480, 2219999):
                    label = '达到' + base.money(cents) + '元及以下'
                    data[side][label] = None
                    if matched and pairs:
                        good = (base.assess(rows[index]) for _, rows, errors in pairs if not errors)
                        hits = sum(r['success'] and r['total'] <= cents for r in good)
                        data[side][label] = dict(次数=hits, 总次数=len(pairs), 比例=base.rate(hits, len(pairs)))
            tiers.append(data)
        fields = [*GROUP, '旧版标识', '新版标识', '旧版开关', '新版开关']
        output.append({**dict(zip(fields, key)), '匹配参考问题': matched, '分档': tiers})
    return dict(计划配对数=len(locked)//2, 实际运行数=len(actual), 未登记运行=extra, 分组=output,
                说明='按预登记计划作分母。非严格配对单列观察，只有双方按时合格才计价。空计划待验收。')


def read_csv(path):
    with path.open(encoding='utf-8-sig', newline='') as stream:
        reader = csv.DictReader(stream)
        if not reader.fieldnames or len(reader.fieldnames) != len(set(reader.fieldnames)):
            raise ValueError('表头为空或重复')
        return list(reader)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    prepare = commands.add_parser('schedule', help='输出计划 CSV')
    prepare.add_argument('registration', type=Path)
    check = commands.add_parser('report', help='输出核对报告 JSON')
    check.add_argument('plan', type=Path)
    check.add_argument('results', type=Path)
    check.add_argument('--unseen', action='store_true', help='已另行核验为真实独立未见日')
    check.add_argument('--reference', nargs=3, metavar=('输入指纹', '道路图指纹', '计价规则'))
    args = parser.parse_args()
    try:
        if args.command == 'schedule':
            rows = schedule(read_csv(args.registration))
            writer = csv.DictWriter(sys.stdout, fieldnames=['计划顺序', *LOCKED])
            writer.writeheader()
            writer.writerows(rows)
        else:
            result = report(read_csv(args.plan), read_csv(args.results),
                            unseen=args.unseen, reference=args.reference)
            print(json.dumps(result, ensure_ascii=False, indent=2))
    except (OSError, ValueError, csv.Error) as exc:
        parser.error(str(exc))


if __name__ == '__main__':
    main()
