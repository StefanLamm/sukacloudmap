import type {Choice} from './plan-draft';
import type {Input, Result, RouteRow, Stop, Task, Vehicle} from './plan-types';
import type {Locks} from './schedule-types';

export type Choices = Record<string, Choice>;
export type Shop = Task & {
  province?: string; city?: string; district?: string; warehouse_name?: string;
  latest_arrival_at?: string; business_close_at?: string; close_at?: string;
  dedicated_quote_available?: boolean; dedicated_quote_version?: {signature: string} | null; quote_id?: string;
};
export const arrangements = {dedicated_auto:'专车（自动分车排线）',common:'共配',unassigned:'待分配'};
export const isVehicle = (mode:string) => !!mode && !Object.hasOwn(arrangements, mode);
export const pieces = (stores:Shop[]) => stores.reduce((n,t)=>n+t.pieces,0);
export const warehouseOf = (v:Vehicle) => v.day_warehouse_id ?? v.warehouse_id;
export const available = (v:Vehicle) => v.day_available ?? v.available;
export function rate(n:number, capacity:number) {
  return capacity>0 ? Number((100*n/capacity).toFixed(1))+'%' : '—';
}
export function deadline(t:Shop) {return t.latest_arrival_at || t.business_close_at || t.close_at;}
export function clock(at:string|undefined, day:string) {
  if(!at || !Number.isFinite(Date.parse(at)))return '—';
  // The backend stores all timestamps with Beijing offset. Keep display independent of device timezone.
  const local=new Date(Date.parse(at)+8*3600_000).toISOString();
  const days=(Date.parse(local.slice(0,10))-Date.parse(day))/86400_000;
  return (days===1?'次日 ':days>1?days+' 日后 ':'')+local.slice(11,16);
}
export function slack(t:Shop,stop?:Stop) {
  if(!stop)return;
  const arrival=deadline(t), close=t.business_close_at??t.close_at;
  const arrivalMs=arrival?Date.parse(arrival)-Date.parse(stop.arrival_at):Infinity;
  const unloadMs=close?Date.parse(close)-Date.parse(stop.unload_start_at):Infinity;
  const ms=Math.min(Number.isFinite(arrivalMs)?arrivalMs:Infinity,Number.isFinite(unloadMs)?unloadMs:Infinity);
  if(Number.isFinite(ms))return {minutes:Math.floor(ms/60000),limit:unloadMs<arrivalMs?'开始卸货':'到店'};
}
export type Issue = '超载' | '超时' | '缺少报价' | '仓库不符' | '报价不兼容' | '配送限制' | '车辆不可用' | '待分配' | '道路异常';
export type Line = {
  car:Vehicle; stores:Shop[]; load:number; order:Map<string,number>; stops:Map<string,Stop>;
  pending:boolean; receipt?:RouteRow; last?:string; tight?:{shop:Shop;minutes:number};
};
export function dispatchModel(input:Input, stores:Shop[], choices:Choices, result?:Result, preview?:Result, providerChanged=false) {
  const warehouseNames=new Map(input.warehouses.map(w=>[String(w.id),String(w.name??w.code??w.id)]));
  const byId=new Map(stores.map(t=>[t.id,t]));
  const mode=(t:Shop)=>choices[t.id]?.mode??'unassigned';
  const groups=new Map(input.vehicles.map(v=>[v.id,[] as Shop[]]));
  const issues=new Map<string,Set<Issue>>();
  const flag=(t:Shop,issue:Issue)=>{
    if(!issues.has(t.id))issues.set(t.id,new Set());
    issues.get(t.id)!.add(issue);
  };
  for(const t of stores) {
    const m=mode(t);
    if(m==='unassigned')flag(t,'待分配');
    else if(m==='common') {
      if(t.delivery_mode==='DEDICATED_ONLY')flag(t,'配送限制');
      else if(t.common_unit_price==null)flag(t,'缺少报价');
    }else{
      if(t.delivery_mode==='COMMON_ONLY')flag(t,'配送限制');
      else if(noQuote(t))flag(t,'缺少报价');
      if(m!=='dedicated_auto'&&!groups.has(m))flag(t,'车辆不可用');
      groups.get(m)?.push(t);
    }
  }
  const basis=preview??result;
  const lines=new Map<string,Line>();
  for(const car of input.vehicles){
    const assigned=groups.get(car.id)!;
    assigned.sort((a,b)=>choices[a.id].order-choices[b.id].order || a.id.localeCompare(b.id));
    const order=new Map(assigned.map((t,i)=>[t.id,i+1]));
    const load=pieces(assigned);
    const row=basis?.routes.find(r=>r.vehicle_id===car.id);
    const pending=(!preview&&providerChanged&&assigned.length>0)||
      (row?.task_ids.length??0)!==assigned.length||assigned.some((t,i)=>row?.task_ids[i]!==t.id);
    // Never show old stops on an edited or emptied route.
    const receipt=pending ? undefined : row;
    const stops=new Map((receipt?.stops??[]).map(s=>[s.task_id,s]));
    const line:Line={car,stores:assigned,load,order,stops,pending,receipt,
      last:stops.get(assigned.at(-1)?.id??'')?.departure_at};
    const incompatible=differentQuotes(assigned);
    for(const t of assigned){
      if(load>car.max_pieces)flag(t,'超载');
      if(!available(car))flag(t,'车辆不可用');
      if(warehouseOf(car)!==t.warehouse_id)flag(t,'仓库不符');
      if(incompatible)flag(t,'报价不兼容');
      const margin=slack(t,stops.get(t.id));
      if(margin){
        if(margin.minutes<0)flag(t,'超时');
        if(!line.tight||line.tight.minutes>margin.minutes)line.tight={shop:t,minutes:margin.minutes};
      }
    }
    lines.set(car.id,line);
  }
  for(const issue of basis?.check.issues??[]){
    const t=issue.task_id && byId.get(issue.task_id);
    if(!t||!lines.get(mode(t))?.receipt)continue;
    if(['BUSINESS_CLOSED','LATEST_ARRIVAL'].includes(issue.code))flag(t,'超时');
    if((issue.code.startsWith('ROAD_') && issue.code!=='ROAD_TIME_UNVERIFIED')||issue.code==='RESTRICTION_UNKNOWN')flag(t,'道路异常');
  }
  const name=(m:string)=>arrangements[m as keyof typeof arrangements]??lines.get(m)?.car.plate??m;
  const warehouse=(id:string)=>warehouseNames.get(id)??id;
  return {lines,byId,issues,mode,name,warehouse};
}
export type DispatchModel = ReturnType<typeof dispatchModel>;
function noQuote(t:Shop){
  // Legacy fixture tasks use quote_id and have no dedicated_quote_version property.
  return t.dedicated_quote_available===false||t.dedicated_quote_version===null;
}
function differentQuotes(stores:Shop[]){
  const keys=stores.map(t=>t.dedicated_quote_version?.signature??t.quote_id).filter(Boolean);
  return new Set(keys).size>1;
}
export function assignment(model:DispatchModel,locks:Locks,stores:Shop[],to:string) {
  const incoming=stores.filter(t=>model.mode(t)!==to);
  const line=model.lines.get(to);
  const after=(line?.load??0)+pieces(incoming);
  const reason=()=>{
    if(!incoming.length)return '';
    if(line && locks.routes.includes(to))return '目标专线已锁定';
    if(line && !available(line.car))return '车辆当日不可用';
    if(!line&&!Object.hasOwn(arrangements,to))return '目标车辆不存在';
    for(const t of incoming){
      const from=model.mode(t);
      if(locks.routes.includes(from))return t.name+' 所属专线已锁定';
      if(locks.vehicle.includes(t.id)||locks.order.includes(t.id))return t.name+' 已锁定车辆或顺序';
      if(locks.mode.includes(t.id) && (to==='unassigned'||(to==='common')!==(from==='common')))return t.name+' 配送方式已锁定';
      if(to==='unassigned')continue;
      if(to==='common'){
        if(t.delivery_mode==='DEDICATED_ONLY')return t.name+' 仅允许专车配送';
        if(t.common_unit_price==null)return t.name+' 缺少共配报价';
        continue;
      }
      if(t.delivery_mode==='COMMON_ONLY')return t.name+' 仅允许共配';
      if(noQuote(t))return t.name+' 缺少专车报价';
      if(line && t.warehouse_id!==warehouseOf(line.car))return t.name+' 与车辆出货仓不同';
    }
    if(line){
      if(line.stores.some(noQuote)||differentQuotes([...line.stores,...incoming]))return '专车报价不兼容';
      if(after>line.car.max_pieces)return '还剩 '+Math.max(0,line.car.max_pieces-line.load)+' 件，调入 '+pieces(incoming)+' 件，超出 '+(after-line.car.max_pieces)+' 件';
    }
    return '';
  };
  return {incoming,after,reason:reason()};
}

// One immutable update per action. Both views and undo history consume the same draft.
export function transfer(choices:Choices,model:DispatchModel,incoming:Shop[],to:string,position?:number):Choices {
  const out={...choices},moved=new Set(incoming.map(t=>t.id));
  for(const [id,line] of model.lines){
    if(id!==to && !line.stores.some(t=>moved.has(t.id)))continue;
    const order=line.stores.filter(t=>!moved.has(t.id));
    if(id===to)order.splice(position==null?order.length:position-1,0,...incoming);
    order.forEach((t,i)=>out[t.id]={mode:id,order:i+1});
  }
  if(!isVehicle(to))incoming.forEach(t=>out[t.id]={mode:to,order:1});
  return out;
}

export function reorder(line:Line,from:number,to:number,locks:Locks) {
  const blocked=locks.routes.includes(line.car.id) || from<1 || to<1 ||
    from>line.stores.length || to>line.stores.length || !Number.isInteger(to) || from===to;
  if(blocked)return;
  const changed=[...line.stores];
  const [t]=changed.splice(from-1,1);
  changed.splice(to-1,0,t);
  const lockedOrder=(arr:Shop[])=>arr.filter(s=>locks.order.includes(s.id)).map(s=>s.id);
  const previous=lockedOrder(line.stores);
  if(lockedOrder(changed).some((id,i)=>previous[i]!==id))return;
  return changed;
}

export function conflictCount(tasks:Task[],input:Input,choices:Choices,result?:Result,preview?:Result) {
  const {issues}=dispatchModel(input,tasks,choices,result,preview);
  return [...issues.values()].filter(set=>!set.has('待分配')).length;
}
