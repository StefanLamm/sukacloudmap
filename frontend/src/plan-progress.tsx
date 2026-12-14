import React, {useState,useEffect} from 'react';
import {api} from './api';
import {deepPlanningStages,planningStageIndex,planningProgressDetails,progressFee,elapsedTimeText,type PlanningProgress} from './plan-metrics';
import {defaultWallSeconds,waitLimitText,type WallWaitPolicy} from './plan-budget';

export type Job={route_mode?:'DRIVING'|'TRUCK'|null;id:string;progress_cursor?:number;status:string;kind:string;budget_seconds?:number;wall_budget_seconds?:number;cancel_requested:boolean;plan_id:string|null;error_message:string|null;created_at?:string;server_now?:string;progress?:PlanningProgress|null};
function jobElapsedMs(createdAt?: string, serverNow?: string, stageElapsed?: number) {
  const created = Date.parse(createdAt ?? '');
  const server = Date.parse(serverNow ?? '');
  if (Number.isFinite(created) && Number.isFinite(server)) return Math.max(0, server - created);
  const fromStage = Number.isFinite(stageElapsed) ? (stageElapsed ?? 0) * 1000 : 0;
  const fromCreation = Number.isFinite(created) ? Date.now() - created : 0;
  return Math.max(0, fromCreation, fromStage);
}

function JobElapsed({job}: {job: Job}) {
  const {created_at: createdAt, server_now: serverNow} = job;
  const stageElapsed = job.progress?.elapsed_seconds;
  const [clock, setClock] = useState(() => {
    const now = performance.now();
    return {now, started: now - jobElapsedMs(createdAt, serverNow, stageElapsed)};
  });

  useEffect(() => {
    const now = performance.now();
    const started = now - jobElapsedMs(createdAt, serverNow, stageElapsed);
    // Responses can repeat the same server time or arrive late. Never rewind.
    setClock(previous => ({now, started: Math.min(previous.started, started)}));
  }, [createdAt, serverNow, stageElapsed]);

  useEffect(() => {
    const timer = window.setInterval(() => {
      const now = performance.now();
      setClock(previous => ({...previous, now}));
    }, 1000);
    return () => window.clearInterval(timer);
  }, []);

  return <small role="timer" aria-live="off">已用 {elapsedTimeText((clock.now - clock.started) / 1000)}</small>;
}

export function JobProgress({job,policy}:{job:Job;policy?:WallWaitPolicy}){
  const progress=job.progress??{};const phase=job.status==='QUEUED'?-1:planningStageIndex(progress.stage);const fee=progressFee(progress.best_fee);
  const manual=job.kind==='MANUAL';const heading=job.cancel_requested?'正在停止，检查可保留的已验证结果':job.status==='QUEUED'?'任务等待执行':manual?'正在核算人工方案的里程、时序和费用':`深度规划 · ${deepPlanningStages[phase]??deepPlanningStages[0]}`;
  const compute=job.budget_seconds??null;const wall=job.wall_budget_seconds??(compute===null?null:defaultWallSeconds(compute,policy));
  const details = planningProgressDetails(progress);
  return <div className="plan-job-content"><b>{heading}</b>{!manual&&<ol className="plan-deep-stages" aria-label="深度规划阶段">{deepPlanningStages.map((label,i)=><li key={label} className={i===phase?'current':i<phase?'done':''} aria-current={i===phase?'step':undefined}>{label}</li>)}</ol>}{!manual&&progress.message&&<small className="plan-job-message">{progress.message}</small>}{!manual&&details&&<small>{details}</small>}{!manual&&<JobElapsed key={job.id} job={job}/>}{!manual&&fee!==null&&<strong className="plan-job-best">当前参考最低费用 ¥{fee}<small>道路复核后确认最终报价</small></strong>}<small>可继续查看业务资料；{waitLimitText(compute,wall)}</small>{job.cancel_requested&&<small>通过完整校验的结果才会保留为草稿；未完成核验的候选不会保存。</small>}</div>;
}


type Delta = Pick<Job,'id'|'status'|'cancel_requested'|'error_message'|'plan_id'|'server_now'> & {
  items:{cursor:number;progress:PlanningProgress}[];
  cursor:number;
  has_more:boolean;
};

export async function pollProgress(job:Job,signal:AbortSignal):Promise<Job>{
  if(job.progress_cursor===undefined)return api<Job>('/planning/jobs/'+job.id,'GET',undefined,signal);
  const path='/planning/jobs/'+job.id+'/progress?after=';
  let cursor=job.progress_cursor, progress=job.progress;
  for(;;){
    const {items,has_more,cursor:next,...state}=await api<Delta>(path+cursor,'GET',undefined,signal);
    if(signal.aborted||state.id!==job.id||next<cursor||(has_more&&next===cursor))throw new Error('任务进度游标无效');
    if(items.length)progress=items[items.length-1].progress;
    cursor=next;
    if(!has_more)return {...job,...state,progress,progress_cursor:cursor};
  }
}
