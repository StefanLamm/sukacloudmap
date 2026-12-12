"""离线核对 V0.19.0 配对 CSV，原文件保持只读。

可扩展列有「实验条件」「历史条件失效数」「是否严格配对」。请用实验条件区分
整单回放、片段提示、无提示及不同试验批次。动态道路默认仅作观察，须确认输入、
可用方向和路况证据可比才可在两侧填「是」。独立性与证据附件仍需人工核验。
"""
import argparse
from collections import Counter, defaultdict
import csv
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from pathlib import Path
import statistics

TEMPLATE = Path(__file__).resolve().parents[3] / '资料库/规划与验收/V0.19.0/配对验收记录.csv'
SIDES = ('旧版', '新版')
TIERS = ('基础', '进阶', '复杂')
SHARED = '配送日 脱敏分组 输入指纹 道路图指纹 计价规则 车队指纹 道路来源 缓存初态 是否注入历史提示 机器与核心上限 档位 随机种子 计算上限秒 总等待上限秒'.split()
HISTORY = '历史应审数 历史送审数 历史复核成功数 历史漏筛数 历史条件失效数'.split()
REFERENCE = ('输入指纹', '道路图指纹', '计价规则')
YES = {'是', '1', 'true', '通过'}
NO = {'否', '0', 'false', '不通过'}


def number(row, key, unit='秒'):
    raw = row.get(key)
    if not raw:
        return None
    try:
        value = Decimal(raw)
        if value.is_finite() and value >= 0 and value < 10**18:
            if unit == '秒':
                return value
            scaled = value * (100 if unit == '元' else 1)
            if scaled == int(scaled):
                return int(scaled)
    except InvalidOperation:
        pass
    raise ValueError(key + '格式错误')


def money(cents):
    if cents is None:
        return None
    value = Decimal(str(cents)) / 100
    return format(value, '.2f' if cents == int(cents) else '.3f')


def rate(n, d):
    if not d:
        return None
    return str((Decimal(n) * 100 / d).quantize(Decimal('.01'), rounding=ROUND_HALF_UP)) + '%'


def assess(row):
    issues, counts = [], {}
    def read(key, unit='秒'):
        try:
            return number(row, key, unit)
        except ValueError as exc:
            issues.append(str(exc))
            return None

    flag = row.get('成功按时发布', '').lower()
    if flag not in YES | NO:
        issues.append('发布结果不明')
    reason = row.get('终止原因', '')
    elapsed, limit = read('受理至落库秒'), read('总等待上限秒')
    first = read('首份已复核可行解秒')
    timeout = (elapsed is not None and limit is not None and elapsed > limit) or any(
        code in reason.upper() for code in ('超时', 'WALL_BUDGET', 'TIMEOUT', '截止超限'))
    total, direct, common = [read(k, '元') for k in ('整单元', '专车元', '共配元')]
    covered, required, violations = [read(k, '数') for k in ('覆盖需求数', '应覆盖需求数', '硬约束违规数')]
    if flag in YES:
        if elapsed is None or limit is None or timeout:
            issues.append('无法证明按时落库' if not timeout else '超过总截止')
        if first is not None and elapsed is not None and first > elapsed:
            issues.append('首解时间晚于落库')
        if row.get('独立核价通过', '').lower() not in YES:
            issues.append('未通过独立核价')
        if not required or covered != required or violations != 0:
            issues.append('覆盖或硬约束不合格')
        if None in (total, direct, common) or direct + common != total:
            issues.append('整单与分项费用缺失或不符')
    success = flag in YES and not issues
    if success and first is None:
        issues.append('首份已复核可行解未计时')
    for field in HISTORY:
        counts[field] = read(field, '数')
    eligible, submitted, verified, missed, invalidated = counts.values()
    if None in (eligible, submitted, verified, missed):
        issues.append('历史复核计数缺失')
    elif not (verified <= submitted <= eligible and missed <= eligible - submitted):
        issues.append('历史复核计数矛盾')
    elif missed:
        issues.append('存在历史漏筛')
    elif eligible > verified and (invalidated is None or eligible != verified + invalidated):
        issues.append('部分历史未复核或失效数不明')
    h, lower = read('当次复核历史最低元', '元'), read('可证下界元', '元')
    if (h is not None) != bool(verified):
        issues.append('历史基准与成功数不符')
    if h is not None and (not success or total > h):
        issues.append('历史费用反弹' if success else '有历史基准但无可行结果')
    gap = None
    if success and lower is not None:
        scope = row.get('证明范围', '')
        if not scope or '候选' in scope or not any(x in scope for x in ('整单', '全局', '同一问题')):
            issues.append('下界证明范围不足')
        elif lower > total:
            issues.append('下界高于可行费用')
        else:
            gap = total - lower
    return dict(success=success, timeout=timeout, issues=issues, counts=counts, total=total,
                first=first, reason=reason, h=h, gap=gap)


def validate(rows, runs):
    errors = []
    if Counter(r.get('旧版或新版') for r in rows) != Counter(SIDES):
        return ['须各有一行旧版和新版']
    for k in SHARED:
        if not rows[0].get(k) or rows[0][k] != rows[1].get(k):
            errors.append(k + '缺失或不一致')
    for row in rows:
        if not row.get('运行编号') or runs[row['运行编号']] != 1:
            errors.append('运行编号缺失或重复')
        for k in ('提交与补丁标识', '实验开关', '证据索引'):
            if not row.get(k):
                errors.append(k + '缺失')
        if row.get('是否严格配对', '').lower() in NO or (
                any(x in row.get('道路来源', '').upper() for x in ('实时', '动态', 'LIVE'))
                and row.get('是否严格配对', '').lower() not in YES):
            errors.append('动态道路或非严格条件仅作运行观察')
        try:
            date.fromisoformat(row.get('配送日', ''))
            if number(row, '随机种子', '数') is None or not all(number(row, k) for k in ('计算上限秒', '总等待上限秒')):
                raise ValueError()
        except ValueError:
            errors.append('日期、种子或预算无效')
    return list(dict.fromkeys(errors))


def summarize_tier(tier, pairs, unseen=False):
    planned = len(pairs)
    counts = Counter()
    deltas, rises, invalid, warnings = [], [], [], []
    old_sum = 0
    dates = defaultdict(set)
    fingerprints = defaultdict(set)
    details = {side: [] for side in SIDES}
    for pid, rows, errors in pairs:
        if errors:
            invalid.append({'配对编号': pid, '问题': errors})
            continue
        old, new = rows
        day = old['配送日']
        dates[day].add(Decimal(old['随机种子']))
        fingerprints[day].add(old['输入指纹'])
        a, b = assess(old), assess(new)
        for side, row, result in zip(SIDES, rows, (a, b)):
            details[side].append((pid, row, result))
            if result['issues']:
                warnings.append({'配对编号': pid, '版本': side, '问题': result['issues']})
        if a['success'] and not b['success'] and not new.get('异常说明'):
            warnings.append({'配对编号': pid, '问题': ['仅旧版成功，须补充新版失败说明']})
        both = a['success'] and b['success']
        counts['双方均成功' if both else '仅旧版成功' if a['success'] else
               '仅新版成功' if b['success'] else '双方均失败'] += 1
        if both:
            delta = a['total'] - b['total']
            old_sum += a['total']
            deltas.append(delta)
            if delta < 0:
                rises.append({'配送日': day, '配对编号': pid, '升费元': money(-delta)})
        reported = new.get('对照减新版元')
        try:
            wrong_delta = bool(reported) and (not both or Decimal(reported) != Decimal(delta) / 100)
        except InvalidOperation:
            wrong_delta = True
        if old.get('对照减新版元') or wrong_delta:
            warnings.append({'配对编号': pid, '问题': ['差额填写错误，按原始费用重算']})
    sample = len(dates) >= 5 and all(len(s) >= 3 for s in dates.values()) and (
        sum(map(len, fingerprints.values())) == len(set().union(*fingerprints.values())))
    report = {'档位': tier, '计划配对数': planned, '严格配对数': planned-len(invalid),
              **{key: counts[key] for key in ('双方均成功','仅旧版成功','仅新版成功','双方均失败')},
              '未纳入严格配对': invalid, '节省合计元': money(sum(deltas)) if deltas else None,
              '降幅': rate(sum(deltas), old_sum), '中位差额元': money(statistics.median(map(Decimal, deltas))) if deltas else None,
              '最差升费元': money(max(0, -min(deltas))) if deltas else None, '升费明细': rises, '未解决问题': warnings}
    for side, entries in details.items():
        good = [r for _, _, r in entries if r['success']]
        prices = [Decimal(r['total']) for r in good]
        times = [r['first'] for r in good if r['first'] is not None]
        report[side] = {
            '按时成功数': len(good), '按时率': rate(len(good), planned),
            '中位费用元': money(statistics.median(prices)) if prices else None,
            '最差费用元': money(max(prices)) if prices else None,
            '首份已复核可行解中位秒': str(statistics.median(times)) if times else None,
            '历史覆盖': {k: sum(r['counts'][k] for _, _, r in entries)
                       if entries and all(r['counts'][k] is not None for _, _, r in entries) else None for k in HISTORY},
            '反弹配对': [pid for pid, _, r in entries if '历史费用反弹' in r['issues']],
            '失败明细': [{'配对编号': pid, '终止原因': r['reason'] or '未记录', '超时': r['timeout'],
                       '异常说明': row.get('异常说明') or None} for pid, row, r in entries if not r['success']],
            '超时数': sum(r['timeout'] for _, _, r in entries),
            '历史未沿用原因': {pid: row['未沿用原因'] for pid, row, _ in entries if row.get('未沿用原因')},
            '首次复核秒': {pid: str(r['first']) for pid, _, r in entries if r['first'] is not None},
            '受理至落库秒': {pid: row['受理至落库秒'] for pid, row, _ in entries if row.get('受理至落库秒')},
            '点击至页面可见秒': {pid: row['点击至页面可见秒'] for pid, row, _ in entries if row.get('点击至页面可见秒')},
            '距下界元': {pid: money(r['gap']) if r['gap'] is not None else '未取得' for pid, _, r in entries},
        }
    reasons = []
    if not unseen or not sample:
        reasons.append('独立未见日或种子样本不足，或未确认未见日')
    if invalid or not deltas or not old_sum:
        reasons.append('配对不完整、无双方成功记录或旧版费用分母为零')
    if not planned:
        reasons = ['无计划记录']
    report['待补'] = reasons
    report['结论'] = ('待验收' if reasons else '未通过' if warnings or sum(deltas) <= 0
                     or counts['仅旧版成功'] > counts['仅新版成功'] else '表内指标通过，附加证据待核')
    return report


def summarize(records, *, unseen=False, reference=None):
    by_id = defaultdict(list)
    runs = Counter()
    for i, source in enumerate(records, 2):
        if None in source:
            raise ValueError(f'第 {i} 行列数超过表头，请检查含逗号的单元格')
        row = {k: (v or '').strip() for k, v in source.items()}
        row['档位'] = row.get('档位', '').removesuffix('规划')
        by_id[row.get('配对编号') or f'缺号行{i}'].append(row)
        runs[row.get('运行编号')] += 1
    groups = defaultdict(lambda: defaultdict(list))
    for pid, rows in by_id.items():
        rows.sort(key=lambda r: r.get('旧版或新版') != '旧版')
        errors = validate(rows, runs)
        first = rows[0]
        if not first.get('配对编号') or first['档位'] not in TIERS:
            errors.append('配对编号或档位无效')
        if first.get('实验条件') != rows[-1].get('实验条件'):
            errors.append('实验条件不一致')
        matched = bool(reference and tuple(first.get(k) for k in REFERENCE) == tuple(reference))
        key = tuple(first.get(k, '') for k in ('实验条件','道路来源','缓存初态','是否注入历史提示')) + (
            first.get('实验开关'), rows[-1].get('实验开关'), matched)
        groups[key][first['档位'] if first['档位'] in TIERS else '未知'].append((pid, rows, errors))
    output = []
    if not groups:
        groups[('', '', '', '', '', '', False)] = {}
    for key, per_tier in groups.items():
        tiers = []
        for tier in (*TIERS, '未知'):
            if tier == '未知' and tier not in per_tier:
                continue
            data = summarize_tier(tier, per_tier.get(tier, []), unseen and not key[-1])
            for side in SIDES:
                for threshold in (2232480, 2219999):
                    label = '达到' + money(threshold) + '元及以下'
                    item = data[side]
                    item[label] = None
                    if key[-1] and data['计划配对数']:
                        hits = 0
                        for _, rows, errors in per_tier[tier]:
                            if not errors:
                                result = assess(rows[SIDES.index(side)])
                                hits += result['success'] and result['total'] <= threshold
                        item[label] = {'次数': hits, '总次数': data['计划配对数'], '比例': rate(hits, data['计划配对数'])}
            tiers.append(data)
        output.append(dict(zip(('实验条件','道路来源','缓存初态','是否注入历史提示','旧版开关','新版开关','匹配参考问题'),key),
                           分档=tiers))
    return {'计划配对数':len(by_id),'分组':output,
            '说明':'仅统计 CSV 已登记计划。缺行或条件不一致计入计划分母，单列待核，不纳入费用。请另核对计划清单、重跑、身份、资源、发布时间及证据索引。空值表示未取得或不适用。'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv', type=Path, nargs='?', default=TEMPLATE)
    parser.add_argument('--unseen', action='store_true', help='已人工确认样本为真实独立未见日')
    parser.add_argument('--reference', nargs=3, metavar=('输入指纹','道路图指纹','计价规则'),
                        help='经核对的 225 店参考问题完整身份，匹配才统计挑战价')
    args = parser.parse_args()
    try:
        with args.csv.open(encoding='utf-8-sig', newline='') as file:
            reader = csv.DictReader(file)
            if not reader.fieldnames or len(set(reader.fieldnames)) != len(reader.fieldnames) or not {'配对编号','运行编号','旧版或新版',*SHARED} <= set(reader.fieldnames):
                parser.error('请使用 V0.19.0 配对验收表头')
            report = summarize(reader, unseen=args.unseen, reference=args.reference)
    except (OSError, ValueError, csv.Error) as error:
        parser.error(str(error))
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
