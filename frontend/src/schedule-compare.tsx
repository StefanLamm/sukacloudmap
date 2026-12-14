import React, {useEffect, useState} from 'react';
import {api} from './api';
import {fleetSummary} from './plan-metrics';
import type {Plan, Result, Vehicle} from './plan-types';

function metrics(result:Result,vehicles:Vehicle[]){
  const fleet=fleetSummary(result.routes,vehicles);
  const late=new Set(result.check.issues.filter(i=>i.task_id&&['BUSINESS_CLOSED','LATEST_ARRIVAL'].includes(i.code)).map(i=>i.task_id));
  return [Number(result.total_fee),Number(result.check.dedicated_fee),Number(result.check.common_fee),
    result.routes.reduce((n,row)=>n+Number(row.regional_surcharge??0),0),
    result.routes.length,fleet.meters/1000,fleet.loadedPercent,late.size];
}
const units=['元','元','元','元','辆','km','%','家'];
const labels=['总费用','专车费用','共配费用','区域附加费','用车数','里程','装载率','超时门店'];
function show(n:number|null,i:number,delta=false) {
  if(n===null||!Number.isFinite(n))return '—';
  const digits=i===4||i===7?0:i===6?1:2;
  const value=Number(n.toFixed(digits));
  return (delta&&value>0?'+':'')+value.toFixed(digits)+(delta&&i===6?' 个百分点':units[i]);
}
export function ScheduleCompare({before,after,vehicles}:{before:Result;after:Result;vehicles:Vehicle[]}) {
  const left=metrics(before,vehicles), right=metrics(after,vehicles);
  const complete=before.fees_complete&&after.fees_complete&&after.comparison?.comparable!==false;
  return <section aria-label="调整指标对比" className="schedule-compare">
    {!complete&&<p>费用不完整或口径不可比，仅显示已核算小计。</p>}
    <dl>{labels.map((name,i)=>{
      const a=left[i],b=right[i];
      return <div key={name}><dt>{!complete&&i===0?'已核算小计':name}</dt>
        <dd>{show(a,i)} → <b>{show(b,i)}</b></dd>
        <dd>{(!complete&&i<4)||a==null||b==null?'—':show(b-a,i,true)}</dd></div>;
    })}</dl>
  </section>;
}

export function ParentComparison({plan}:{plan:Plan}) {
  const [open,setOpen]=useState(false), [parent,setParent]=useState<Plan>(), [error,setError]=useState('');
  useEffect(()=>{
    if(!open||parent||!plan.parent_id)return;
    const controller=new AbortController();
    setError('');
    api<Plan>('/planning/plans/'+plan.parent_id,'GET',undefined,controller.signal)
      .then(value=>{if(!controller.signal.aborted)setParent(value);})
      .catch(()=>{if(!controller.signal.aborted)setError('无法读取调整前方案，请收起后重试。');});
    return ()=>controller.abort();
  },[open,parent,plan.parent_id]);
  return <details className="schedule-detail" onToggle={e=>setOpen(e.currentTarget.open)}>
    <summary>查看调整前后明细 {parent&&' · V'+parent.version+' → V'+plan.version}</summary>
    {parent?<ScheduleCompare before={parent.result} after={plan.result} vehicles={plan.input.vehicles}/>:error||'读取中…'}
  </details>;
}
