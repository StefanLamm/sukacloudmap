import React from 'react';
import {elapsedTimeText,progressFee} from './plan-metrics';
import type {Result} from './plan-types';

type Fee=string|null;
export type HistoryReview={
  latest_version:number|null;latest_fee:Fee;verified_min_fee:Fee;verified_min_version:number|null;
  latest_same_snapshot?:boolean|null;latest_input_changes?:string[];saved_fee_difference?:Fee;
  latest_verified_fee?:Fee;delta_latest_verified?:Fee;
  current_fee:Fee;delta_latest:Fee;delta_verified:Fee;adopted_version:number|null;
  eligible:number;submitted:number;verified:number;skipped:number;failed:number;partial:boolean;
  versions:{version:number;status:'VERIFIED'|'FAILED'|'SKIPPED';reason:string;saved_fee:Fee;verified_fee:Fee}[];
};
const amount=(fee:Fee|undefined,missing:string)=>progressFee(fee)===null?missing:'¥'+fee;
function difference(value:Fee|undefined,verified=false){
  if(value==null||!/^[-+]?\d+(?:\.\d{1,2})?$/.test(value))return '缺少可比费用';
  return Number(value)===0?'持平':(Number(value)<0?(verified?'节省 ¥':'减少 ¥'):'增加 ¥')+value.replace(/^[-+]/,'');
}

function HistoricalFees({history:h}:{history?:HistoryReview}){
  if(!h)return <p>旧版未记录历史复核结果。</p>;
  if(!h.eligible&&!h.latest_version)return <p>无历史版本，本轮没有可比较的历史费用。</p>;
  const cross=h.latest_same_snapshot===false;
  return <>
    <div>上版保存价 {h.latest_version?`V${h.latest_version}`:''}
      <strong>{amount(h.latest_fee,'费用不可用')}</strong>
      {cross?'跨快照账面差额':h.latest_same_snapshot?'同快照账面差额':'快照关系未记录，账面差额'} · {difference(h.saved_fee_difference??h.delta_latest)}
      {cross&&<small>{h.latest_input_changes?.length?h.latest_input_changes.join('、'):'输入快照不同'}，保存价仅供参考。</small>}
      {h.latest_verified_fee!=null&&<small>上版本轮复核价 {amount(h.latest_verified_fee,'费用不可用')} · {difference(h.delta_latest_verified,true)}</small>}
    </div>
    <div>{h.partial?'已复核范围内最低':'本次复核历史最低价'} {h.verified_min_version?`V${h.verified_min_version}`:''}
      <strong>{amount(h.verified_min_fee,h.failed?'历史整单复核未通过':'未完成历史整单复核')}</strong>
      {h.verified_min_fee!=null?`较复核基准 · ${difference(h.delta_verified,true)}`:`复核失败 ${h.failed}，未送审 ${h.skipped}`}
    </div>
  </>;
}

export function PlanComparison({result}:{result:Result}){
  const a=result.algorithm,h=a.history,c=result.comparison;
  return <>
    {c&&<div className="plan-comparison">{result.fees_complete&&c.comparable&&c.delta!=null?<><b>核算前 ¥{c.previous_total} → 冻结报价核算后 ¥{c.current_total??result.total_fee}</b><span>{difference(c.delta)}</span>{c.previous_dedicated!==undefined&&<small>专车 ¥{c.previous_dedicated} → ¥{c.current_dedicated}，共配 ¥{c.previous_common} → ¥{c.current_common}</small>}</>:'存在未核算费用，处理后再比较调整差额。'}{c.input_changed&&<small>本次费用对比包含仓库归属或其他规划输入变化，请结合快照查看。</small>}</div>}
    {a.mode==='DAILY_DEEP_PORTFOLIO'&&result.fees_complete&&<div className="plan-review">
      <div className="plan-review-grid">
        <HistoricalFees history={h}/>
        <div>本轮已核验方案费用
          <strong>{amount(h?.current_fee,h?'未通过整单复核':'旧版未记录')}</strong>
          {h?.adopted_version?`沿用 V${h.adopted_version}`:h?.current_fee?'采用本轮搜索结果':'未记录采用来源'}</div>
      </div>
      <p>{a.first_verified_total_wait_seconds!=null?'首次独立复核通过 '+elapsedTimeText(a.first_verified_total_wait_seconds):'未记录首次独立复核用时'}
        {a.first_complete_total_wait_seconds==null&&' · 未记录首份完整候选用时'}
        {a.first_history_match_total_wait_seconds!=null&&' · 首次达到历史基准 '+elapsedTimeText(a.first_history_match_total_wait_seconds)}</p>
      <p>{!a.cost_certificate&&'整单费用下界未取得 · '}{a.cost_candidate_pool_optimal===true?'仅证明在选线器收到的候选集中费用最低':'未证明候选集费用最低'}。候选集结论不覆盖未生成的线路。</p>
      {h&&h.versions.length>0&&<details><summary>历史复核 · 应审 {h.eligible}，送审 {h.submitted}，通过 {h.verified}，失败 {h.failed}，未送审 {h.skipped}</summary>
        <ul>{h.versions.map(v=><li key={v.version}>V{v.version} · 保存价 {amount(v.saved_fee,'未记录')} ·
          {v.status==='VERIFIED'?'复核 '+amount(v.verified_fee,'费用不可用'):v.status==='FAILED'?'复核失败':'未送审'} · {v.reason}</li>)}</ul>
      </details>}
    </div>}
  </>;
}
