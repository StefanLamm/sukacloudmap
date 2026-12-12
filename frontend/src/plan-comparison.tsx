import React from 'react';
import {elapsedTimeText,progressFee} from './plan-metrics';
import type {Result} from './plan-types';

type Fee=string|null;
export type HistoryReview={
  latest_version:number|null;latest_fee:Fee;verified_min_fee:Fee;verified_min_version:number|null;
  current_fee:Fee;delta_latest:Fee;delta_verified:Fee;adopted_version:number|null;
  eligible:number;submitted:number;verified:number;skipped:number;failed:number;partial:boolean;
  versions:{version:number;status:'VERIFIED'|'FAILED'|'SKIPPED';reason:string;saved_fee:Fee;verified_fee:Fee}[];
};
const amount=(fee:Fee|undefined,missing:string)=>progressFee(fee)===null?missing:'¥'+fee;
function difference(value:Fee|undefined){
  if(value==null||!/^[-+]?\d+(?:\.\d{1,2})?$/.test(value))return '缺少可比费用';
  return Number(value)===0?'持平':(Number(value)<0?'节省 ¥':'增加 ¥')+value.replace(/^[-+]/,'');
}
export function PlanComparison({result}:{result:Result}){
  const a=result.algorithm,h=a.history;
  return <>
    {result.comparison&&<div className="plan-comparison">{result.comparison.comparable&&result.comparison.delta!=null?<><b>核算前 ¥{result.comparison.previous_total} → 最新报价 ¥{result.comparison.current_total??result.total_fee}</b><span>{Number(result.comparison.delta)>0?'增加':Number(result.comparison.delta)<0?'减少':'差额'} ¥{Math.abs(Number(result.comparison.delta)).toFixed(2)}</span>{result.comparison.previous_dedicated!==undefined&&<small>专车 ¥{result.comparison.previous_dedicated} → ¥{result.comparison.current_dedicated}；共配 ¥{result.comparison.previous_common} → ¥{result.comparison.current_common}</small>}</>:'存在未核算费用，处理后再比较调整差额。'}{result.comparison.input_changed&&<small>本次费用对比包含仓库归属或其他规划输入变化，请结合快照查看。</small>}</div>}
    {a.mode==='DAILY_DEEP_PORTFOLIO'&&<div className="plan-review">
      <div className="plan-review-grid">
        <div>本轮开始时最新版本 {h?.latest_version?`V${h.latest_version}`:''}
          <strong>{amount(h?.latest_fee,h?.latest_version?'费用不可用':h?'无历史版本':'旧版未记录')}</strong>
          较上版 · {difference(h?.delta_latest)}</div>
        <div>{h?.partial?'已复核范围内最低':'本次复核历史最低价'} {h?.verified_min_version?`V${h.verified_min_version}`:''}
          <strong>{amount(h?.verified_min_fee,h?'无通过复核的历史整单':'旧版未记录')}</strong>
          较复核基准 · {difference(h?.delta_verified)}</div>
        <div>当前最低可行价
          <strong>{amount(h?.current_fee,h?'未通过整单复核':'旧版未记录')}</strong>
          {h?.adopted_version?`沿用 V${h.adopted_version}`:h?.current_fee?'采用本轮搜索结果':'未记录采用来源'}</div>
      </div>
      <p>{a.first_verified_total_wait_seconds!=null?'首次独立复核通过 '+elapsedTimeText(a.first_verified_total_wait_seconds):'未记录首次独立复核用时'}
        {a.first_complete_total_wait_seconds==null&&' · 未记录首份完整候选用时'}
        {a.first_history_match_total_wait_seconds!=null&&' · 首次达到历史基准 '+elapsedTimeText(a.first_history_match_total_wait_seconds)}</p>
      <p>{!a.cost_certificate&&'整单费用下界未取得 · '}{a.cost_candidate_pool_optimal===true?'已证明在本轮候选集中费用最低':'未证明本轮候选集费用最低'}，结论仅适用于已生成的线路。</p>
      {h&&h.versions.length>0&&<details><summary>历史复核 · 应审 {h.eligible}，送审 {h.submitted}，通过 {h.verified}，失败 {h.failed}，未送审 {h.skipped}</summary>
        <ul>{h.versions.map(v=><li key={v.version}>V{v.version} · 保存价 {amount(v.saved_fee,'未记录')} ·
          {v.status==='VERIFIED'?'复核 '+amount(v.verified_fee,'费用不可用'):v.status==='FAILED'?'复核失败':'未送审'} · {v.reason}</li>)}</ul>
      </details>}
    </div>}
  </>;
}
