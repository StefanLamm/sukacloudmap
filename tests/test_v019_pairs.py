from scripts.summarize_v019_pairs import summarize


def pair(pid, old='100.00', new='98.00', day='2026-10-01', seed='0'):
    rows = []
    for side, price in [('旧版', old), ('新版', new)]:
        rows.append(dict(配对编号=pid,运行编号=pid+side,旧版或新版=side,提交与补丁标识=side,
            配送日=day,脱敏分组='A',输入指纹='input'+day,道路图指纹='graph',计价规则='pricing',车队指纹='fleet',
            道路来源='冻结',缓存初态='预载',是否注入历史提示='否',实验开关='默认',机器与核心上限='4核',
            档位='基础',随机种子=seed,计算上限秒='1000',总等待上限秒='2800',历史应审数='0',历史送审数='0',
            历史复核成功数='0',历史漏筛数='0',受理至落库秒='20',首份已复核可行解秒='3',
            整单元=price,共配元=price,专车元='0',覆盖需求数='2',应覆盖需求数='2',硬约束违规数='0',
            成功按时发布='是',独立核价通过='是',证据索引=pid+side))
    return rows


def first(rows, **kwargs):
    return summarize(rows, **kwargs)['分组'][0]['分档'][0]


def test_empty_zero_and_fractional_median():
    assert first([])['旧版']['按时率'] is None
    zero = first(pair('z','0','0'))
    assert zero['降幅'] is None and zero['结论']=='待验收'
    both = first(pair('a') + pair('b','100.00','101.01'))
    assert both['节省合计元']=='0.99' and both['中位差额元']=='0.495'
    assert both['降幅']=='0.50%' and both['最差升费元']=='1.01'
    assert both['升费明细'][0]['配对编号']=='b'


def test_failed_categories_timeout_history_and_lower_bound():
    a,b,c,d = map(pair, 'abcd')
    a[1].update(历史应审数='1',历史送审数='1',历史复核成功数='1',当次复核历史最低元='95',
                可证下界元='80',证明范围='候选池')
    b[0]['受理至落库秒']='2800.01'
    c[1]['覆盖需求数']='1'
    d[1]['独立核价通过']='否'
    d[0]['共配元']='0'
    report = first(a+b+c+d)
    assert [report[k] for k in ('双方均成功','仅旧版成功','仅新版成功','双方均失败')]==[1]*4
    assert report['旧版']['超时数']==1 and report['新版']['按时率']=='50.00%'
    assert report['新版']['反弹配对']==['a'] and report['新版']['距下界元']['a']=='未取得'
    assert report['节省合计元']=='2.00'


def test_unmatched_duplicate_and_dynamic_pairs_do_not_enter_cost_statistics():
    a,b,c = map(pair, 'abc')
    a[1]['随机种子']='2'
    b[1]['运行编号']=b[0]['运行编号']
    report = first(a+b+c[:1])
    assert report['计划配对数']==3 and report['严格配对数']==0 and report['节省合计元'] is None
    for row in c:
        row['道路来源']='实时'
    assert first(c)['严格配对数']==0
    assert len(summarize(a+c)['分组'])==2


def test_challenge_requires_exact_identity_and_uses_all_planned_runs():
    a,b = pair('a','22200.00','22199.99'),pair('b')
    b[1]['成功按时发布']='否'
    key='达到22199.99元及以下'
    assert first(a)['新版'][key] is None
    result=first(a+b,reference=('input2026-10-01','graph','pricing'))
    assert result['新版'][key]==dict(次数=1,总次数=2,比例='50.00%')


def test_unseen_requires_independent_inputs_and_distinct_seeds():
    rows=[row for day in range(1,6) for seed in range(3)
          for row in pair(f'{day}-{seed}',day=f'2026-10-0{day}',seed=str(seed))]
    assert first(rows,unseen=True)['结论'].startswith('表内指标通过')
    for row in rows:
        row['输入指纹']='重复历史'
    assert first(rows,unseen=True)['结论']=='待验收'
