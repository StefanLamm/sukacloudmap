import React, {useEffect, useMemo, useRef, useState} from 'react';
import {ChevronDown, Map, Redo2, Undo2} from 'lucide-react';
import {api} from './api';
import {ErrorMessage} from './ui';
import {deliveryModeLabel} from './delivery-mode';
import {DispatchWorkbench} from './dispatch-workbench';
import {conflictCount, pieces} from './dispatch-model';
import {type Capabilities, manualMaxSeconds} from './plan-budget';
import {roadName} from './plan-metrics';
import {makeDraft, type Draft} from './plan-draft';
import type {Example, Plan, Result, Task} from './plan-types';
import {modeLabel, type Insertion, type Locks} from './schedule-types';
import {baseline, changedLines, readDraft, saveDraft, storageKey, type Frame, type History} from './schedule-draft';
import {ScheduleCompare} from './schedule-compare';
import {ScheduleMap} from './schedule-map';
import './schedule.css';

export type ManualRequest = {
  draft: Draft; locks:Locks; optimize_remaining:boolean; optimize_routes:boolean; budget_seconds:number; note:string;
};
type Props = {
  current:Plan|Example; tasks:Task[]; accountId?:string; groupId?:string; cap:Capabilities|null; busy:boolean;
  onDirty:(dirty:boolean,saved:boolean)=>void; onSubmit:(request:ManualRequest)=>void;
};
type Trial={result:Result;changed_vehicle_ids:string[]};
export function ScheduleEditor({current,tasks,accountId,groupId,cap,busy,onDirty,onSubmit}:Props) {
  const plan='version' in current?current:undefined;
  const {input,result}=current;
  const key=plan&&accountId?storageKey(plan,accountId,groupId):undefined;
  const base=useMemo(()=>baseline(result),[result]);
  const [history,setHistory]=useState(()=>readDraft(key,base,tasks,input.vehicles));
  const {frame,past,future,records}=history;
  const {choices,locks,note,optimize,budget}=frame;
  const [saved,setSaved]=useState(frame!==base);
  const [resumed,setResumed]=useState(frame!==base);
  const [selected,setSelected]=useState<string[]>([]);
  const [vehicleId,setVehicleId]=useState('');
  const [focusLine,setFocusLine]=useState(0);
  const [map,setMap]=useState(false);
  const [pending,setPending]=useState(false);
  const [error,setError]=useState('');
  const [trial,setTrial]=useState<Trial>();
  const summary=useRef<HTMLElement>(null);
  const work=useRef<AbortController|null>(null);
  useEffect(()=>{if(resumed)onDirty(true,true);},[]);
  useEffect(()=>{
    setTrial(undefined);setError('');setPending(false);
    return ()=>{work.current?.abort();work.current=null;};
  },[cap]);

  useEffect(()=>{
    if(trial)summary.current?.scrollIntoView?.({block:'center',behavior:'smooth'});
  },[trial]);

  function apply(next:History,action:string) {
    const changed=JSON.stringify(next.frame)!==JSON.stringify(base);
    if(!changed)next={...next,frame:base};
    const record=new Date().toLocaleTimeString('zh-CN',{hour12:false})+' · '+action;
    // Group consecutive keystrokes without losing the previous value on undo.
    const typing=action==='编辑版本备注'||action==='调整核算时限';
    const coalesce=typing&&records.at(-1)?.endsWith(' · '+action);
    const state={...next,past:coalesce?past:next.past,records:[...(coalesce?records.slice(0,-1):records),record].slice(-50)};
    const ok=saveDraft(key,state,changed);
    setHistory(state);setSaved(ok);setResumed(false);
    onDirty(changed,ok);setError('');
    if(next.frame.choices!==choices)setTrial(undefined);
  }
  function edit(values:Partial<Frame>,description:string) {
    apply({frame:{...frame,...values},past:[...past,frame].slice(-50),future:[],records},description);
  }
  function step(undo:boolean){
    const stack=undo?past:future;
    if(!stack.length)return;
    apply({frame:stack.at(-1)!,past:undo?past.slice(0,-1):[...past,frame],
      future:undo?[...future,frame]:future.slice(0,-1),records},undo?'撤销':'重做');
  }

  const draft=useMemo(()=>makeDraft(tasks,choices),[tasks,choices]);
  const diff=useMemo(()=>changedLines(draft.routes,result),[draft,result]);
  const unassigned=tasks.filter(t=>!choices[t.id]||choices[t.id].mode==='unassigned');
  const conflict=tasks.find(t=>{
    const m=choices[t.id]?.mode;
    return m&&m!=='unassigned'&&(m==='common'?t.delivery_mode==='DEDICATED_ONLY':t.delivery_mode==='COMMON_ONLY');
  });
  const providerChanged=!!(plan?.road_provider&&cap?.road_provider&&cap.road_provider!==plan.road_provider);
  const conflicts=conflictCount(tasks,input,choices,providerChanged?undefined:result,trial?.result);
  const inherited=plan?.route_mode?cap?.route_modes?.[plan.route_mode]:undefined;
  const unknown=plan&&(plan.route_mode===null||(!plan.route_mode&&!!cap?.route_modes));
  const disabled=busy||pending;
  const blocked=disabled||!!conflict||!!unknown||!!plan&&(!cap||inherited?.available===false||
    (!cap.route_modes&&cap.road_source==='LIVE'&&cap.live_calls_enabled&&!cap.truck_key_configured));
  const stale=!trial&&(JSON.stringify(choices)!==JSON.stringify(base.choices)||diff.size>0||providerChanged);
  const pendingCount=trial?0:providerChanged?new Set([...diff,...draft.routes.map(r=>r.vehicle_id)]).size:diff.size;

  async function request<T>(action:string,extra:object={}):Promise<T> {
    if(blocked||work.current)throw Error('当前暂时无法算路，请检查路径方式和服务状态。');
    const controller=new AbortController();
    work.current=controller;setPending(true);setError('');
    try {
      const response=await api<T>('/planning/plans/'+current.id+'/'+action,'POST',
        {draft,locks,road_provider:cap?.road_provider,...extra},controller.signal);
      if(controller.signal.aborted)throw Error('算路设置已变化，请重新试算。');
      return response;
    }catch(e){
      if(controller.signal.aborted)throw new DOMException('请求已取消','AbortError');
      throw e;
    }finally{
      if(work.current===controller){work.current=null;setPending(false);}
    }
  }
  async function preview(){
    setTrial(undefined);
    try{setTrial(await request<Trial>('preview'));}
    catch(e){if(!(e instanceof Error&&e.name==='AbortError'))setError(e instanceof Error?e.message:'局部试算失败，调整内容已保留。');}
  }
  async function recommend(task_id:string,vehicle_id:string) {
    return (await request<{items:Insertion[]}>('insertions',{task_id,vehicle_id})).items;
  }
  function submit(remaining:boolean){
    onSubmit({draft,locks,optimize_remaining:remaining,optimize_routes:optimize||remaining,budget_seconds:budget,note});
  }
  return <section className="schedule" aria-label="人工调整">
    <header className="schedule-head">
      <div><h3>人工调度</h3>
        {plan?<span>{plan.route_mode?modeLabel(plan.route_mode)+'路径规划 · 继承自总规划'+(plan.root_version?' V'+plan.root_version:'')+' · 只读':'来源路径方式未记录'}
          {cap?.road_provider&&' · '+roadName(cap.road_provider)}</span>:<span>固定道路演练</span>}</div>
      <div className="schedule-actions">
        {key&&saved&&<small>{resumed?'已恢复本机草稿':frame===base?'已还原':'本机已自动保存'}</small>}
        <button className="button secondary" disabled={disabled||!past.length} onClick={()=>step(true)}><Undo2 size={14}/>撤销</button>
        <button className="button secondary" disabled={disabled||!future.length} onClick={()=>step(false)}><Redo2 size={14}/>重做</button>
        <button className="button secondary" disabled={disabled||frame===base}
          onClick={()=>{apply({frame:base,past:[...past,frame].slice(-50),future:[],records},'还原调整前');setSelected([]);setTrial(undefined);}}>还原调整前</button>
        <button className="button secondary" aria-expanded={map} onClick={()=>setMap(!map)}><Map size={14}/>调度地图<ChevronDown size={13}/></button>
      </div>
    </header>
    <details className="schedule-log"><summary>调整记录 · {records.length} 条</summary>
      <ol>{records.slice().reverse().map((record,i)=><li key={i}>{record}</li>)}</ol>
    </details>
    {key&&!saved&&frame!==base&&<ErrorMessage text="浏览器无法保存草稿，请在离开前完成核算。"/>}
    {unknown&&<ErrorMessage text="无法确认历史方案的路径方式，请先重新总规划。"/>}
    {inherited?.available===false&&<ErrorMessage text={inherited.notice}/>}
    {providerChanged&&<p className="schedule-warn">原方案使用{roadName(plan?.road_provider)}，本次改用{roadName(cap?.road_provider)}，将重新计算全部道路。原方案保留供对比。</p>}
    {stale&&<p className="schedule-warn">人工选择已修改，费用与地图尚未更新。原时刻和轨迹仅供对照，请进行局部试算。</p>}
    {map&&<ScheduleMap providerChanged={providerChanged} {...{input,tasks,result,choices,selected,vehicleId}} preview={trial?.result} changed={diff}
      onSelect={setSelected} onVehicle={id=>{setVehicleId(id);if(id)setFocusLine(x=>x+1);}}/>}
    <DispatchWorkbench providerChanged={providerChanged} focusLine={focusLine} {...{input,tasks,result,choices,locks,selected,vehicleId}} busy={disabled}
      onSelect={setSelected} onVehicle={setVehicleId} preview={trial?.result}
      onChange={(choices,description,locks=frame.locks)=>edit({choices,locks},description)}
      recommend={plan&&(!blocked||pending)?recommend:undefined}/>
    {trial&&<section ref={summary} className="schedule-trial" aria-live="polite">
      <b>局部试算 · 涉及 {trial.changed_vehicle_ids.length} 条线路 · 未保存版本</b>
      <ScheduleCompare before={result} after={trial.result} vehicles={input.vehicles}/>
      {trial.result.check.issues.length>0&&<details><summary>试算提示 · {trial.result.check.issues.length} 条</summary>
        <ul>{trial.result.check.issues.map((issue,i)=><li key={i}>{tasks.find(t=>t.id===issue.task_id)?.name} {issue.message}</li>)}</ul></details>}
    </section>}
    {error&&<div className="schedule-error"><ErrorMessage text={error}/></div>}
    {conflict&&<ErrorMessage text={conflict.code+' 仅允许'+deliveryModeLabel(conflict.delivery_mode)+'，请修改配送安排。'}/>}
    <div className="schedule-settings">
      <label>是否优化线路<select value={optimize?'yes':'no'} disabled={disabled} onChange={e=>edit({optimize:e.target.value==='yes'},'调整核算方式')}>
        <option value="no">不优化，按人工排序核算</option><option value="yes">优化指定车辆内的顺序</option>
      </select></label>
      {plan&&<><label>人工核算时限（秒）<input type="number" min={1} max={manualMaxSeconds} value={budget} disabled={disabled}
        onChange={e=>edit({budget:Math.min(manualMaxSeconds,Math.max(1,Math.trunc(Number(e.target.value)||1)))},'调整核算时限')}/></label>
        <label>版本备注<input value={note} maxLength={240} disabled={disabled} placeholder="填写调整原因（选填）"
          onChange={e=>edit({note:e.target.value},'编辑版本备注')}/></label></>}
    </div>
    {plan&&<p className="schedule-hint">按所选版本的冻结报价核算。局部试算保留草稿，自动分车在完整核算时处理。优化剩余线路会重新分配未锁定门店并另存新版本。</p>}
    <footer className="schedule-foot">
      <span>{trial&&<button className="text-button" onClick={()=>summary.current?.scrollIntoView?.({block:"center"})}>查看试算</button>} 待分配 <b>{unassigned.length} 店 / {pieces(unassigned)} 件</b> · 冲突 <b>{conflicts} 店</b> · 待试算 <b>{pendingCount} 线</b></span>
      <div className="schedule-actions">
        {plan&&<><button className="button secondary" disabled={blocked} onClick={()=>void preview()}>{pending?'计算中…':'局部试算'}</button>
          <button className="button secondary" disabled={blocked} onClick={()=>submit(true)}>优化剩余线路</button></>}
        <button className="button primary" disabled={blocked} onClick={()=>submit(false)}>{busy?'正在核算…':'开始核算'}</button>
      </div>
    </footer>
  </section>;
}
