import {deliveryModeLabel} from './delivery-mode';
import React, {useEffect, useId, useMemo, useRef, useState} from 'react';
import {ArrowDown, ArrowUp, CheckCircle2, Download, Play, Route, Square, Truck} from 'lucide-react';
import {api} from './api';
import {DayData} from './demand-panel';
import {ErrorMessage, Spinner} from './ui';
import {Pagination,PageSize,pageIndex} from './pagination';
import {LocationMap} from './location-map';
import {buildPlanMap,roadSegments,routeColors} from './plan-map';
import './plan-panel.css';
import {fleetSummary,optimizationLabel,optimizationStop,roadReferenceSummary,beijingReferenceTime,deepValidationLabel,elapsedTimeText,roadName} from './plan-metrics';
import type {Task,Vehicle,Result,Input,PlanMeta,Plan,Example,Segment,RouteRow,Stop} from './plan-types';
import {type Choice,taskList,initialChoices,makeDraft} from './plan-draft';
import {type Job,JobProgress,pollProgress} from './plan-progress';
import {type Capabilities,automaticBudgets,automaticBudgetOptions,manualDefaultSeconds,manualMaxSeconds,defaultWallSeconds,waitLimitText} from './plan-budget';
import {PlanHistory} from './plan-history';
import {PlanComparison} from './plan-comparison';
import {confirmDiscard} from './unsaved';
import {onMapProviderApplied} from './map-provider-events';

const colors=routeColors;
const text=(e:unknown)=>e instanceof Error?e.message:'操作失败，请重试。';
const shortTime=(s:string)=>s?.replace('T',' ').replace('+08:00','')??'—';
type PlanProps={day:string;groupId?:string;demand:DayData|null;notify:(s:string)=>void};
export function PlanPanel(props:PlanProps){
  return <ScopedPlanPanel key={JSON.stringify([props.day,props.groupId])} {...props}/>;
}
function ScopedPlanPanel({day,groupId,demand,notify}:PlanProps){
  const [versions,setVersions]=useState<PlanMeta[]>([]);const [versionTotal,setVersionTotal]=useState(0);const [offset,setOffset]=useState(0);const [historySize,setHistorySize]=useState<PageSize>(10);const historyGeneration=useRef(0);
  const [plan,setPlan]=useState<Plan|null>(null);const [example,setExample]=useState<Example|null>(null);const [job,setJob]=useState<Job|null>(null);
  const [busy,setBusy]=useState(false);const [error,setError]=useState('');
  const [budget,setBudget]=useState(automaticBudgets[0].budget_seconds);
  const [manualBudget,setManualBudget]=useState(manualDefaultSeconds);
  const [cap,setCap]=useState<Capabilities|null>(null);const budgetId=useId();
  const budgetOptions=automaticBudgetOptions(cap?.planning_budget_options);
  const liveRoads = cap?.road_source === 'LIVE' && cap.live_calls_enabled && cap.truck_key_configured;
  const liveProvider = !cap ? '' : cap.road_source==='TEST_GRID' ? '模拟' : roadName(cap.road_provider);
  const missingWebKey = cap?.road_source==='LIVE' && cap.live_calls_enabled && !cap.truck_key_configured;
  const [optimizeRoutes,setOptimizeRoutes]=useState(false);
  const [choices,setChoices]=useState<Record<string,Choice>>({});const [editing,setEditing]=useState(false);const [dirty,setDirty]=useState(false);const [note,setNote]=useState('');
  const [mapVehicle,setMapVehicle]=useState('all');const [routeMapId,setRouteMapId]=useState<string|null>(null);
  useEffect(()=>{setMapVehicle('all');setRouteMapId(null);},[plan?.id,example?.id]);
  const [resultQuery,setResultQuery]=useState('');const [resultPage,setResultPage]=useState(0);const [resultSize,setResultSize]=useState<PageSize>(10);const [issuePage,setIssuePage]=useState(0);const [issueSize,setIssueSize]=useState<PageSize>(10);
  const [sub,setSub]=useState<'routes'|'common'|'errors'|'map'>('routes');const [query,setQuery]=useState('');const [page,setPage]=useState(0);const [pageSize,setPageSize]=useState<PageSize>(10);const [head,setHead]=useState(0);
  const selectionGeneration=useRef(0);const dirtyRef=useRef(dirty);dirtyRef.current=dirty;
  const alive=useRef(true);useEffect(()=>{alive.current=true;return()=>{alive.current=false;};},[]);
  const active=job&&['QUEUED','RUNNING'].includes(job.status);const current=example??plan;const result=current?.result;
  const tasks=useMemo(()=>current?taskList(current.input):[],[current]);const taskById=new Map(tasks.map(t=>[t.id,t]));
  // Background selection retains the token captured before history loading;
  // later user actions invalidate both the list and plan response.
  async function loadVersions(start=offset,open=false,size=historySize){const initialSelection=selectionGeneration.current;const request=++historyGeneration.current;const r=await api<{items:PlanMeta[];total:number;head_version:number}>(`/planning/days/${day}/plans?offset=${start}&limit=${size}${groupId?'&group_id='+encodeURIComponent(groupId):''}`).catch(e=>{if(alive.current&&request===historyGeneration.current)throw e;});if(!alive.current||request!==historyGeneration.current||!r)return;setVersions(r.items);setVersionTotal(r.total);setHead(r.head_version);if(open&&r.items[0]&&initialSelection===selectionGeneration.current&&!dirtyRef.current)await openPlan(r.items[0].id,true,initialSelection);}
  async function openPlan(id:string,force=false,initialSelection?:number){if(initialSelection!==undefined&&(initialSelection!==selectionGeneration.current||dirtyRef.current))return;if(!force&&dirtyRef.current&&!await confirmDiscard('当前人工选择尚未重算保存，切换版本会丢弃这些未提交选择。确定切换？'))return;const generation=initialSelection??++selectionGeneration.current;let r:Plan;try{r=await api<Plan>('/planning/plans/'+id);}catch(e){if(!alive.current||generation!==selectionGeneration.current||initialSelection!==undefined&&dirtyRef.current)return;throw e;}if(!alive.current||generation!==selectionGeneration.current||initialSelection!==undefined&&dirtyRef.current)return;setPlan(r);setExample(null);setChoices(initialChoices(r.result));setEditing(false);setDirty(false);setPage(0);setQuery('');setResultPage(0);}

  useEffect(()=>{
    let generation=0;
    function loadCapabilities(){
      const request=++generation;
      setCap(null);
      api<Capabilities>('/planning/capabilities').then(value=>{
        if(request===generation)setCap(value);
      }).catch(e=>{if(request===generation)setError(text(e));});
    }
    loadCapabilities();
    const unsubscribe=onMapProviderApplied(loadCapabilities);
    return ()=>{generation++;unsubscribe();};
  },[]);
  useEffect(()=>{
    loadVersions(0,true).catch(e=>setError(text(e)));
    api<{items:Job[]}>('/planning/days/'+day+'/jobs?'+(groupId?'group_id='+encodeURIComponent(groupId)+'&':'')+'active_only=true').then(r=>{
      if(alive.current) setJob(current=>current??r.items.find(j=>['QUEUED','RUNNING'].includes(j.status))??null);
    }).catch(e=>setError(text(e)));
  },[]);
  useEffect(()=>{
    if(!active||!job)return;
    const id=job.id;
    let observed:Job=job;
    let pollError="";
    let stopped=false;
    let timer:number|undefined;
    let timeout:number|undefined;
    let pending:AbortController|undefined;
    async function poll() {
      const request = new AbortController();
      pending = request;
      timeout = window.setTimeout(()=>request.abort(), 10000);
      try {
        const r=await pollProgress(observed,request.signal);
        observed=r;
        window.clearTimeout(timeout);
        if(stopped||!alive.current)return;
        if(pollError){setError(current=>current===pollError?"":current);pollError="";}
        const running=['QUEUED','RUNNING'].includes(r.status);
        setJob(current=>running&&current?.id===id ? {
          ...r,
          budget_seconds:r.budget_seconds??current.budget_seconds,
          wall_budget_seconds:r.wall_budget_seconds??current.wall_budget_seconds,
          cancel_requested:current.cancel_requested||r.cancel_requested,
        } : r);
        if(!running){
          if(r.error_message)setError(r.error_message);
          if(r.plan_id){
            setBusy(true);
            try{
              await openPlan(r.plan_id,true);if(!alive.current)return;await loadVersions(0);
              if(alive.current){setOffset(0);notify(r.status==='CANCELLED'?'已取消，并保留停止前的结果草稿':r.kind==='MANUAL'?'核算完成，已保存新方案版本':'新方案版本已保存');}
            }catch(e){if(alive.current)setError(text(e));}
            finally{if(alive.current)setBusy(false);}
          }
          return;
        }
      }catch(e){if(!stopped&&!request.signal.aborted){pollError=text(e);setError(pollError);}}
      finally {window.clearTimeout(timeout);pending=undefined;}
      if(!stopped)timer=window.setTimeout(poll,700);
    }
    timer=window.setTimeout(poll,250);
    return()=>{stopped=true;window.clearTimeout(timer);window.clearTimeout(timeout);pending?.abort();};
  },[active,job?.id]);
  useEffect(()=>{const handler=(e:BeforeUnloadEvent)=>{if(dirtyRef.current){e.preventDefault();e.returnValue='';}};const leave=(e:Event)=>{if(dirtyRef.current)(e as CustomEvent<Promise<boolean>[]>).detail.push(confirmDiscard('离开会丢失尚未重算保存的人工选择。'));};window.addEventListener('beforeunload',handler);window.addEventListener('suka-before-leave',leave);return()=>{window.removeEventListener('beforeunload',handler);window.removeEventListener('suka-before-leave',leave);};},[]);

  async function start(kind:'OPTIMIZE'|'MANUAL'){
    const snapshot=kind==='MANUAL'?plan?.snapshot_id:demand?.latest_snapshot?.id;if(!snapshot)return;
    const jobBudget=kind==='MANUAL'?manualBudget:budget;
    setBusy(true);setError('');
    try{
      const r=await api<Job>('/planning/jobs','POST',{snapshot_id:snapshot,...(cap?.road_provider?{road_provider:cap.road_provider}:{}),...(groupId?{group_id:groupId}:{}),expected_head:head,kind,optimize_routes:kind==='MANUAL'&&optimizeRoutes,budget_seconds:jobBudget,call_limit:null,seed:0,note,...(kind==='MANUAL'?{draft:makeDraft(tasks,choices),parent_id:plan?.id}:{})});
      setJob({...r,budget_seconds:r.budget_seconds??jobBudget});
    }catch(e){setError(text(e));}finally{setBusy(false);}
  }
  async function showExample(id:string){if(dirtyRef.current&&!await confirmDiscard('当前人工选择尚未重算保存，切换样例会丢弃这些未提交选择。确定切换？'))return;setBusy(true);setError('');try{const generation=++selectionGeneration.current;const r=await api<Example>('/planning/examples/'+id);if(!alive.current||generation!==selectionGeneration.current)return;setExample(r);setChoices(initialChoices(r.result));setEditing(false);setDirty(false);setPage(0);setResultPage(0);setSub('routes');}catch(e){setError(text(e));}finally{setBusy(false);}}
  async function recalcExample(){if(!example)return;setBusy(true);setError('');try{const generation=++selectionGeneration.current;const r=await api<Example>('/planning/examples/'+example.id+'/recalculate'+(optimizeRoutes?'?optimize_routes=true':''),'POST',makeDraft(tasks,choices));if(!alive.current||generation!==selectionGeneration.current)return;setExample(r);setDirty(false);notify(r.result.check.valid?'样例重算通过；固定道路不可用于执行':'样例冲突已保留，请继续调整');}catch(e){setError(text(e));}finally{setBusy(false);}}
  async function versionAction(action:'confirm'|'restore'){if(!plan)return;setBusy(true);setError('');try{const generation=++selectionGeneration.current;const r=await api<Plan>(`/planning/plans/${plan.id}/${action}`,'POST',{expected_head:head,note});if(!alive.current||generation!==selectionGeneration.current)return;setPlan(r);setExample(null);setEditing(false);setDirty(false);setChoices(initialChoices(r.result));await loadVersions(0);setOffset(0);notify(action==='confirm'?'已创建人工确认版本':'历史方案已恢复为新草稿');}catch(e){setError(text(e));}finally{setBusy(false);}}
  function touchEditor(){selectionGeneration.current++;dirtyRef.current=true;setDirty(true);}
  function change(id:string,mode:string){setChoices(old=>({...old,[id]:{mode,order:Math.max(0,...Object.values(old).filter(c=>c.mode===mode).map(c=>c.order))+1}}));touchEditor();}
  function move(id:string,direction:number){const c=choices[id];const group=tasks.filter(t=>choices[t.id]?.mode===c.mode).sort((a,b)=>choices[a.id].order-choices[b.id].order||a.id.localeCompare(b.id));const index=group.findIndex(t=>t.id===id);const next=group[index+direction];if(!next)return;[group[index],group[index+direction]]=[group[index+direction],group[index]];setChoices(old=>{const out={...old};group.forEach((t,i)=>out[t.id]={...out[t.id],order:i+1});return out;});touchEditor();}
  const currentDraft=useMemo(()=>makeDraft(tasks,choices),[tasks,choices]);const taskOrders=useMemo(()=>{const orders=new Map<string,number>();for(const r of currentDraft.routes)r.task_ids.forEach((id,i)=>orders.set(id,i+1));return orders;},[currentDraft]);
  const conflict=tasks.find(t=>{
    const mode=choices[t.id]?.mode;
    if(!mode||mode==='unassigned')return false;
    return mode==='common'?t.delivery_mode==='DEDICATED_ONLY':t.delivery_mode==='COMMON_ONLY';
  });
  const filtered=tasks.filter(t=>[t.code,t.name].some(v=>v.includes(query)));const editorPage=pageIndex(page,filtered.length,pageSize);const visible=filtered.slice(editorPage*pageSize,editorPage*pageSize+pageSize);
  const vehicles=current?.input.vehicles??[];const proof=result?.check;const fleet=fleetSummary(result?.routes??[],vehicles);const references=roadReferenceSummary(result?.routes??[]);const blockingIssues=proof?.issues.filter(issue=>issue.code!=='DRIVING_REFERENCE')??[];
  const demandSnapshot=demand?.latest_snapshot;
  const sameSnapshot=plan&&demandSnapshot?.id===plan.snapshot_id?demandSnapshot:null;
  const matchingInputProof=demand&&plan?.input_changed===false&&sameSnapshot?.input_changed===false&&
    typeof sameSnapshot.equivalent_input_fingerprint==='string'&&
    sameSnapshot.equivalent_input_fingerprint===demand.input_fingerprint;
  const planStale=Boolean(plan&&(plan.input_changed||sameSnapshot?.input_changed||
    (demand&&plan.input_fingerprint!==demand.input_fingerprint&&!matchingInputProof)));
  const filteredCommon=(result?.common??[]).filter(r=>{const t=taskById.get(r.task_id);return !resultQuery||Boolean(t&&(t.code+t.name).includes(resultQuery));});const commonPages=Math.ceil(filteredCommon.length/resultSize);const commonPage=Math.min(resultPage,Math.max(0,commonPages-1));const unassignedPage=pageIndex(resultPage,result?.unassigned.length??0,resultSize);const conflictPage=pageIndex(issuePage,proof?.issues.length??0,issueSize);
  const savedProvider = !example && result && (['LIVE','DRIVING'].includes(result.road_source) ||
    (result.road_source==='UNVERIFIED' && result.routes.some(r=>r.segments.some(s=>s.source==='LIVE'))))
    ? roadName(result.algorithm.road_provider) : '';
  const mapped=buildPlanMap(current?.input.warehouses??[],taskById,result?.routes??[],(result?.common??[]).map(row=>row.task_id),mapVehicle==='all'?undefined:mapVehicle);
  const inlineMap=routeMapId?buildPlanMap(current?.input.warehouses??[],taskById,result?.routes??[],[],routeMapId):null;
  return <div className="plan-workspace">
    <section className="panel plan-launch">
      <div><div className="section-kicker">PLAN & REVIEW</div><h2>生成配送方案</h2><p className="muted">自动多轮搜索、汇总线路并联合选优，经道路复核后保存找到的最低费用可行方案。</p></div>
      <div className="plan-launch-actions">
        <fieldset className="plan-budget-picker" aria-describedby={budgetId+'-wait'} disabled={busy||!!active}>
          <legend>优化计算时限</legend>
          <div className="plan-budget-options">
            {budgetOptions.map(({budget_seconds,label})=><label key={budget_seconds} className="plan-budget-option">
              <input type="radio" name={budgetId} value={budget_seconds} checked={budget===budget_seconds} onChange={()=>setBudget(budget_seconds)}/>
              <span className="plan-budget-segment">{label}<small>{budget_seconds} 秒</small></span>
            </label>)}
          </div>
        </fieldset>
        <div className="plan-call-policy">
          <span>{liveProvider}算路调用次数</span>
          <b aria-label={liveProvider+'算路调用上限'}>{cap?.live_calls_enabled&&cap.truck_key_configured?(cap.max_calls==null?'无限制':cap.max_calls+'次'):'外部算路关闭'}</b>
          <small>{cap?.qps!==undefined&&`每秒最多 ${cap.qps} 次，`}可取消任务</small>
        </div>
        <button className="button primary" disabled={busy||!!active||!cap||missingWebKey||!demand?.latest_snapshot||demand.latest_snapshot.input_changed} onClick={()=>void start('OPTIMIZE')}><Play size={15}/> 开始规划</button>
      </div>
      <div className="plan-reference-policy"><b>自动深度规划</b><span>多轮多起点搜索 → 汇总线路 → 联合选优 → 道路复核与修复 → 保存方案</span><small>{!cap?'正在读取算路设置…':liveRoads?'搜索、核算和复核均使用本轮'+liveProvider+'回执。道路等待计入总等待上限。':cap.road_source==='TEST_GRID'?'当前为隔离测试道路，只保存测试结果，不提供真实道路核验。':missingWebKey?liveProvider+'地图缺少服务端密钥，请联系管理员在「API接口」中配置并应用。':'当前入口未开放'+liveProvider+'算路，无法核算新专车道路。'}</small></div>
      <p className="plan-launch-note" id={budgetId+'-wait'}>{waitLimitText(budget,defaultWallSeconds(budget,cap?.wall_wait_policy))}。{demand?.latest_snapshot?`输入快照 V${demand.latest_snapshot.version} · ${day}`:'请先导入需求并冻结输入快照。'} · 规划采用全部仓库的冻结输入{cap?.road_source==='TEST_GRID'?' · 正在使用非地理模拟路网，仅供隔离测试；结果不能执行':cap?.route_mode==='DRIVING'?` · 驾车参考规划：未核验货车限行；${liveRoads?'按每秒限流排队生成道路轨迹，总调用次数不限。':'本轮外部调用关闭，可查看已保存轨迹。'}`:!cap?.live_calls_enabled?' · 本轮真实调用关闭，无法核验的专车任务仅在允许共配且有单价时可转共配，否则列入未分配。':''}</p>
    </section>
    <ErrorMessage text={error}/>
    {active&&<div className="plan-job" role="status" aria-atomic="true"><Spinner/><JobProgress job={job!} policy={cap?.wall_wait_policy}/><button className="button secondary" disabled={job?.cancel_requested} onClick={()=>{api<Job>('/planning/jobs/'+job!.id+'/cancel','POST').then(r=>setJob(v=>v?.id===job?.id&&v?{...v,cancel_requested:r.cancel_requested}:v)).catch(e=>setError(text(e)));}}><Square size={13}/>{job?.cancel_requested?'正在停止':'取消任务'}</button></div>}
    <div className="plan-history-layout"><section className="panel plan-main"><div className="panel-toolbar"><div className="panel-title"><Route size={17}/><h2>{example?'固定道路演练':plan?`方案 V${plan.version}`:'方案结果'}</h2>{plan&&!example&&<span className="count">{plan.status==='CONFIRMED'?'已确认':'草稿'}</span>}</div><div className="toolbar-actions">{current&&<button className="button secondary" disabled={busy||!!active} onClick={()=>{selectionGeneration.current++;setEditing(!editing);setPage(0);}}><Truck size={14}/>{editing?'收起人工调整':'人工调整'}</button>}{plan&&!example&&<a className="button secondary" href={'/api/planning/plans/'+plan.id+'/export.xlsx'}><Download size={14}/> 导出 Excel</a>}</div></div>
    {!current&&<div className="table-empty plan-empty"><Route size={32}/><h3>方案将保存在这里</h3><p>导入需求后开始规划，或使用右侧固定样例检查排线与人工调整。</p></div>}
    {current&&result&&proof&&<>
      {!example&&result.road_source==='DRIVING'&&<div className="plan-banner">驾车参考方案：未核验货车限高、限重、限行及计划发车时刻，路线、预计到店和费用需人工核对，不能确认执行。</div>}{!example&&result.road_source==='DRIVING'&&result.routes.some(r=>r.segments.some(s=>s.request?.coordinate_policy==='EXPLICIT_REFERENCE_CONVERSION_TO_GCJ02'))&&<p className="plan-launch-note">部分位置采用坐标换算，原资料保留；请核对实际位置。</p>}{!example&&result.road_source==='FIXTURE'&&<div className="plan-banner fixture">隔离测试：使用非地理模拟道路，里程、费用、时刻仅用于验收，不是实际承运或导航方案。</div>}{example&&<div className="plan-banner fixture">固定道路测试 · {example.id} · 不写入业务数据 · 不可确认执行{plan&&<button className="text-button" onClick={async()=>{if(dirtyRef.current&&!await confirmDiscard('尚未重算的选择会丢失，确定返回业务方案？'))return;setExample(null);setEditing(false);setDirty(false);setChoices(initialChoices(plan.result));}}>返回业务方案</button>}</div>}
      {!example&&planStale&&<div className="plan-banner">输入已变化。本版本保留原始费用、时序与道路证据；请重新冻结输入后规划。</div>}
      <div className="plan-totals"><div><span>{!result.fees_complete?'已核算小计（费用不完整）':result.road_source==='DRIVING'?'驾车参考费用':'方案费用'}</span><strong>¥ {result.total_fee}</strong></div><div><span>{result.fees_complete?'专车 / 共配费用':'专车 / 共配已核算小计'}</span><b>¥ {proof.dedicated_fee} / ¥ {proof.common_fee}</b></div><div><span>任务 / 件数 / 用车</span><b>{proof.task_count} 票 · {proof.total_pieces} 件 · {proof.used_vehicles} 辆</b></div><div><span>专车总里程 / 件数装载率</span><b>{(fleet.meters/1000).toFixed(2)} km · {fleet.loadedPercent===null?'—':fleet.loadedPercent.toFixed(1)+'%'}</b><small>总支出优先，同费用下缩短里程</small></div><div><span>独立复核</span><b className={!blockingIssues.length?'':'plan-danger'}>{!blockingIssues.length?'分配校验通过':`${blockingIssues.length} 项待处理`}</b><small>{result.road_source==='DRIVING'?'驾车参考，货车限行待核验':result.road_source==='FIXTURE'?'固定测试道路':result.road_source==='COMMON_ONLY'?'全共配方案':result.confirmable?'货车道路已核验':'专车道路待核验'}</small></div></div>
      {!example&&plan?.snapshot_created_at&&<p className="plan-reference-summary">报价取自输入快照 V{plan.snapshot_version} · 冻结于 {plan.snapshot_created_at.replace('T',' ').replace('+08:00','')}（北京时间）</p>}
      <PlanComparison result={result}/>
      <div className="plan-algorithm">{optimizationLabel(result.algorithm.mode,result.algorithm.optimality_proven)} · {optimizationStop(result.algorithm.stop_reason)}{savedProvider&&' · 道路来源 '+savedProvider+'地图'}{result.fees_complete&&result.algorithm.cost_certificate
        ? (result.algorithm.cost_certificate.cost_optimal
          ? ` · 已达到本单费用下界 ¥${result.algorithm.cost_certificate.lower_bound}`
          : ` · 整单费用下界 ¥${result.algorithm.cost_certificate.lower_bound} · 距下界 ¥${result.algorithm.cost_certificate.absolute_gap}（理论差距，不能当作预计节省金额）`)
        : !result.algorithm.optimality_proven&&' · 未证明全局最低'} {result.algorithm.mode!=='DAILY_DEEP_PORTFOLIO'&&result.algorithm.distinct_route_count!==undefined?`· 已比较 ${result.algorithm.distinct_route_count} 条候选线路`:''} {result.algorithm.first_complete_total_wait_seconds!=null&&` · 首份完整候选用时 ${elapsedTimeText(result.algorithm.first_complete_total_wait_seconds)}`}{result.algorithm.total_wait_elapsed_seconds!==undefined?`· 本次任务用时 ${elapsedTimeText(result.algorithm.total_wait_elapsed_seconds)}`:result.algorithm.elapsed_seconds!==undefined?`· 规划阶段用时 ${elapsedTimeText(result.algorithm.elapsed_seconds)}`:''}{result.algorithm.all_common_baseline?` · 全共配基线 ¥${result.algorithm.all_common_baseline}`:''}{result.algorithm.road_stats?` · 外部调用 ${result.algorithm.road_stats.calls} 次 / 缓存命中 ${result.algorithm.road_stats.cache_hits} 次`:''}{result.algorithm.road_stats?.dispatch_peak_one_second!==undefined&&` · 本任务请求峰值 ${result.algorithm.road_stats.dispatch_peak_one_second} 次/秒`}</div>
      {result.algorithm.mode==='DAILY_DEEP_PORTFOLIO'&&<p className="plan-deep-validation">{deepValidationLabel(result.algorithm.final_validation,result.algorithm.road_provider)}</p>}{references.count>0&&<p className="plan-reference-summary">{references.historical?'历史实路参考':'实路参考'} · 采集时间（北京时间）：{beijingReferenceTime(references.oldest)}{references.newest!==references.oldest?' 至 '+beijingReferenceTime(references.newest):''}{references.missingTime?' · 部分路段未记录时间':''}。{liveRoads?'开始核算会向'+liveProvider+'获取本轮道路。':''}</p>}{editing&&<div className="plan-editor"><div className="plan-editor-heading"><div><h3>人工调整配送方式、车辆和顺序</h3><p>选择是否优化线路后点击“开始核算”，按所选版本的冻结报价重新计算里程、到店时间和费用，保存新版本并与核算前费用对比。可直接选择车辆，或选择“专车（自动分车排线）”，由系统按货量、线路与费用分配车辆；共配及指定车辆保持人工选择。</p></div><button className="button primary" disabled={busy||!!active||!!conflict||(!example&&(!cap||missingWebKey))} onClick={()=>void (example?recalcExample():start('MANUAL'))}><Play size={14}/> {busy||active?'正在核算…':'开始核算'}</button></div><div className="plan-manual-policy"><label htmlFor="manual-optimize">是否优化线路</label><select id="manual-optimize" disabled={busy||!!active} value={optimizeRoutes?'yes':'no'} onChange={e=>{setOptimizeRoutes(e.target.value==='yes');touchEditor();}}><option value="no">不优化，严格按人工排序核算</option><option value="yes">优化，搜索约束内最低费用分车与线路</option></select><small>{optimizeRoutes?'指定车辆保持不变；自动专车依据容量与路线分配。小规模枚举，大规模限时搜索，并标明是否已证明最优。':'指定车辆按人工相对顺序核算；选择自动专车的任务仍会自动分车排线。'}</small>
      {!example&&<><label htmlFor={budgetId+'-manual'}>人工核算时限（秒）</label><input id={budgetId+'-manual'} type="number" min={1} max={manualMaxSeconds} value={manualBudget} disabled={busy||!!active} onChange={e=>setManualBudget(Math.max(1,Math.min(manualMaxSeconds,Number(e.target.value)||1)))}/></>}
      </div>{conflict&&<ErrorMessage text={conflict.code+' 仅允许'+deliveryModeLabel(conflict.delivery_mode)+'，请修改配送安排。'}/>}{dirty&&<p className="plan-dirty">人工选择已修改，费用与地图尚未更新。完成调整后点击“开始核算”。</p>}<input aria-label="搜索调整门店" placeholder="搜索门店编号或名称" value={query} onChange={e=>{setQuery(e.target.value);setPage(0);}}/><div className="table-scroll"><table className="accounts-table"><thead><tr><th>门店 / 件数</th><th>配送方式与车辆</th><th>当前顺序</th><th>调整顺序</th></tr></thead><tbody>{visible.map(t=>{const c=choices[t.id]??{mode:'unassigned',order:1};return <tr key={t.id}><td><b>{t.code} · {t.name}</b><small className="cell-secondary">{t.pieces} 件 · {deliveryModeLabel(t.delivery_mode)}{t.delivery_mode!=='DEDICATED_ONLY'&&<>{t.delivery_mode==='COMMON_ONLY'?' ':' · 共配 '}{t.common_unit_price==null?'未配置单价':`¥${t.common_unit_price}/件`}</>}</small></td><td><select aria-label={'配送安排 '+t.code} value={c.mode} disabled={busy||!!active} onChange={e=>change(t.id,e.target.value)}><option value="dedicated_auto" disabled={t.delivery_mode==='COMMON_ONLY'}>专车（自动分车排线）</option><option value="common" disabled={t.delivery_mode==='DEDICATED_ONLY'}>共配</option><option value="unassigned">未分配</option>{vehicles.map(v=><option key={v.id} value={v.id} disabled={t.delivery_mode==='COMMON_ONLY'}>{v.plate??v.id} · {v.max_pieces}件 · {(v.day_available??v.available)?'可用':'不可用'}</option>)}</select></td><td>{c.mode==='dedicated_auto'?'核算后自动分配':['common','unassigned'].includes(c.mode)?'—':taskOrders.get(t.id)}</td><td><div className="toolbar-actions"><button className="icon-button" aria-label={'上移 '+t.code} disabled={busy||!!active||['common','unassigned','dedicated_auto'].includes(c.mode)} onClick={()=>move(t.id,-1)}><ArrowUp size={15}/></button><button className="icon-button" aria-label={'下移 '+t.code} disabled={busy||!!active||['common','unassigned','dedicated_auto'].includes(c.mode)} onClick={()=>move(t.id,1)}><ArrowDown size={15}/></button></div></td></tr>;})}</tbody></table></div><Pagination label="人工调整" total={filtered.length} page={editorPage} pageSize={pageSize} disabled={busy||!!active} onPageChange={setPage} onPageSizeChange={size=>{setPageSize(size);setPage(0);}}/><label htmlFor="plan-note">版本备注</label><input id="plan-note" maxLength={240} placeholder="填写本次调整原因（选填）" value={note} onChange={e=>setNote(e.target.value)}/></div>}
      <nav className="plan-result-tabs" aria-label="方案详情">{([['routes','专车线路'],['common',`共配 ${result.common.length} 票`],['errors',`异常 ${result.unassigned.length} 票`],['map','地图与行驶轨迹']] as const).map(([id,label])=><button key={id} className={sub===id?'selected':''} onClick={()=>{setSub(id);setResultPage(0);}}>{label}</button>)}</nav>
      {sub==='routes'&&<div className="plan-routes">{result.routes.map((r,i)=><article className="route-card" key={r.vehicle_id+'-'+i}><header><span className="route-color" style={{background:colors[i%colors.length]}}/><h3>{r.plate??r.vehicle_id}</h3><span>{r.pieces}/{vehicles.find(v=>v.id===r.vehicle_id)?.max_pieces??'—'} 件 · {(r.meters/1000).toFixed(3)} km</span><b>¥ {r.fee??'待核验'}</b></header><p>{r.task_ids.map(id=>taskById.get(id)?.name??id).join(' → ')}{Number(r.regional_surcharge)>0&&<small className="cell-secondary">报价已含区域附加费 ¥{r.regional_surcharge}，按冻结报价规则收取。</small>}</p><div className="route-track-toolbar"><span>道路轨迹 {roadSegments(r).length}/{r.task_ids.length} 段</span><button className="button secondary" aria-label={'查看行驶轨迹 '+(r.plate??r.vehicle_id)} disabled={!!example} onClick={()=>setRouteMapId(routeMapId===r.vehicle_id?null:r.vehicle_id)}>{routeMapId===r.vehicle_id?'收起轨迹':'查看行驶轨迹'}</button></div>{routeMapId===r.vehicle_id&&inlineMap&&<div className="route-inline-map"><p>仓库出发，按配送顺序展示；箭头表示行驶方向。</p><LocationMap points={inlineMap.points} lines={inlineMap.lines} label={(r.plate??r.vehicle_id)+'行驶轨迹'}/>{inlineMap.lines.length<r.task_ids.length&&<p className="map-service-error">{inlineMap.lines.length?`已返回 ${inlineMap.lines.length}/${r.task_ids.length} 段道路，缺失路段未绘制。`:example||result.road_source==='FIXTURE'?'此样例没有真实道路轨迹。':'该方案尚无真实道路轨迹，请关联仓库和门店坐标后，使用'+liveProvider+'算路重新规划或重算。'}</p>}</div>}{r.errors.map((e,n)=><ErrorMessage key={n} text={e.message}/>)}<div className="table-scroll"><table className="accounts-table"><thead><tr><th>顺序 / 门店</th><th>件数</th><th>预计到店</th><th>开始卸货 / 等待</th><th>预计离店</th></tr></thead><tbody>{r.stops.map((s,n)=><tr key={s.task_id+'-'+n}><td>{n+1} · {taskById.get(s.task_id)?.name??s.task_id}</td><td>{s.pieces}</td><td>{shortTime(s.arrival_at)}</td><td>{shortTime(s.unload_start_at)}<small className="cell-secondary">等待 {Number((s.wait_seconds/60).toFixed(1))} 分钟</small></td><td>{shortTime(s.departure_at)}</td></tr>)}</tbody></table></div></article>)}{!result.routes.length&&<p className="table-empty">此版本没有专车线路。请在共配与异常中核对全部任务。</p>}</div>}
      {sub==='common'&&<><p className="field-hint">共配仅核算件数和单价，不安排或校验到店时间、营业时间、卸货时间及最晚到店限制。</p><div className="plan-list-filter"><input aria-label="搜索共配门店" placeholder="搜索共配门店编号或名称" value={resultQuery} onChange={e=>{setResultQuery(e.target.value);setResultPage(0);}}/><span>{filteredCommon.length} 票</span></div><div className="table-scroll"><table className="accounts-table"><thead><tr><th>门店</th><th>件数</th><th>费用</th><th>到店时间</th><th>原因</th></tr></thead><tbody>{filteredCommon.slice(commonPage*resultSize,commonPage*resultSize+resultSize).map(r=><tr key={r.task_id}><td>{taskById.get(r.task_id)?.name??r.task_id}</td><td>{r.pieces}</td><td>¥ {r.fee??'未配置'}</td><td>无需校验</td><td>{/到店|经营|卸货|时间/.test(r.reason)&&!/共配.*不校验/.test(r.reason)?`历史专车候选说明（共配不校验到店）：${r.reason}`:r.reason}</td></tr>)}</tbody></table>{!filteredCommon.length&&<p className="table-empty">没有匹配的共配任务。</p>}</div><Pagination label="共配任务" total={filteredCommon.length} page={commonPage} pageSize={resultSize} onPageChange={setResultPage} onPageSizeChange={size=>{setResultSize(size);setResultPage(0);}}/></>}
      {sub==='errors'&&<div className="plan-errors">{proof.issues.slice(conflictPage*issueSize,conflictPage*issueSize+issueSize).map((e,i)=><ErrorMessage key={i} text={`${e.task_id?taskById.get(e.task_id)?.name??e.task_id:''} ${e.message}`}/>)}{proof.issues.length>0&&<Pagination label="核算冲突" total={proof.issues.length} page={conflictPage} pageSize={issueSize} onPageChange={setIssuePage} onPageSizeChange={size=>{setIssueSize(size);setIssuePage(0);}}/>}{result.unassigned.slice(unassignedPage*resultSize,unassignedPage*resultSize+resultSize).map(r=><article key={r.task_id}><b>{taskById.get(r.task_id)?.name??r.task_id} · {r.pieces} 件</b><p>{r.reason}</p></article>)}{result.unassigned.length>0&&<Pagination label="未分配任务" total={result.unassigned.length} page={unassignedPage} pageSize={resultSize} onPageChange={setResultPage} onPageSizeChange={size=>{setResultSize(size);setResultPage(0);}}/>}{proof.valid&&<p><CheckCircle2 size={17}/> 全部任务已分配，分配校验通过。</p>}</div>}
      {sub==='map'&&<div className="plan-map"><p>按配送顺序展示{savedProvider}道路轨迹，颜色与专车线路一致，箭头表示方向。共配显示门店位置。</p><label htmlFor="map-vehicle">查看车辆轨迹</label><select id="map-vehicle" value={mapVehicle} onChange={e=>setMapVehicle(e.target.value)}><option value="all">全部车辆</option>{result.routes.map(r=><option key={r.vehicle_id} value={r.vehicle_id}>{r.plate??r.vehicle_id} · {roadSegments(r).length}/{r.task_ids.length}段</option>)}</select>{example?<div className="table-empty">此固定样例没有真实坐标与道路折线，仅用于费用和时序回归。</div>:<LocationMap points={mapped.points} lines={mapped.lines} label="方案配送地图"/>}{!mapped.lines.length&&!example&&<p className="muted">当前方案没有返回道路轨迹。{liveRoads&&'请使用'+liveProvider+'算路重新规划或重算。'}缺失路段不会以直线代替。</p>}</div>}
      {!example&&plan&&<div className="plan-confirm"><span>{plan.status==='CONFIRMED'?'此版本已人工确认':!result.confirmable?result.road_source==='DRIVING'?'驾车参考方案需人工核对货车限行，当前不能确认执行':'请先处理异常或完成专车道路核验':planStale?'输入已变化，需要重新规划':'全部任务已复核，可人工确认'}</span><a className="text-button" href={'/api/planning/plans/'+plan.id+'/export.json'}>下载证据 JSON</a><button className="button primary" disabled={busy||!!active||dirty||planStale||!result.confirmable||plan.version!==head||plan.status==='CONFIRMED'} onClick={()=>void versionAction('confirm')}><CheckCircle2 size={15}/> 确认此方案</button></div>}
    </>}
    </section><aside className="plan-history">
      <PlanHistory versions={versions} versionTotal={versionTotal} selected={example?null:plan} head={head}
        offset={offset} historySize={historySize} disabled={busy||!!active}
        refresh={()=>{void loadVersions().catch(e=>setError(text(e)));}}
        open={id=>{void openPlan(id).catch(e=>setError(text(e)));}}
        changePage={(start,size)=>{setOffset(start);setHistorySize(size);void loadVersions(start,false,size).catch(e=>setError(text(e)));}}
        restore={()=>void versionAction('restore')}/><section className="panel plan-examples"><h3>固定道路演练</h3><p>检查联合排线、改车、改方式及顺序，不产生真实接口费用。</p><button className="button secondary" disabled={busy||!!active} onClick={()=>void showExample('MIXED_56')}>混合配送 · 预期 ¥56</button><button className="button secondary" disabled={busy||!!active} onClick={()=>void showExample('SHARED_40')}>车辆共享 · 预期 ¥40</button></section></aside></div>
  </div>;
}
