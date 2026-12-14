import type {RoadProvider} from './plan-metrics';
export type BudgetOption={budget_seconds:number;label:string};
export type WallWaitPolicy={extra_compute_multiplier:number;extra_min_seconds:number;extra_max_seconds:number;includes_queue:boolean;includes_road_wait:boolean};
export type RouteCapability={available:boolean;notice:string;qps:number;live_calls_enabled:boolean;truck_key_configured:boolean};
export type Capabilities={route_modes?:Record<'TRUCK'|'DRIVING',RouteCapability>;road_provider?:RoadProvider;live_calls_enabled:boolean;truck_key_configured:boolean;max_calls:number|null;qps?:number;road_source:string;route_mode?:string;wall_wait_policy?:WallWaitPolicy;planning_budget_options?:unknown};
export const automaticBudgets: readonly BudgetOption[] = [
  {budget_seconds:1000,label:'基础规划'},
  {budget_seconds:2000,label:'进阶规划'},
  {budget_seconds:3000,label:'复杂规划'},
];
export const manualDefaultSeconds=300;
export const manualMaxSeconds=24000;

export function automaticBudgetOptions(options:unknown):readonly BudgetOption[]{
  if(Array.isArray(options)&&options.length===automaticBudgets.length&&automaticBudgets.every(
    (tier,index)=>options[index]?.budget_seconds===tier.budget_seconds&&options[index]?.label===tier.label
  ))return options;
  return automaticBudgets;
}

export function defaultWallSeconds(compute:number,policy?:WallWaitPolicy):number|null{if(!policy||![policy.extra_compute_multiplier,policy.extra_min_seconds,policy.extra_max_seconds].every(Number.isFinite))return null;return compute+Math.min(policy.extra_max_seconds,Math.max(policy.extra_min_seconds,compute*policy.extra_compute_multiplier));}
export function waitLimitText(compute:number|null,wall:number|null){
  const computeLimit=compute===null?'优化计算上限以服务端任务为准':`优化计算上限 ${compute} 秒`;
  return `${computeLimit}；${wall===null?'总等待上限以服务端任务为准':`总等待上限 ${wall} 秒（含排队、道路及复核）`}`;
}
