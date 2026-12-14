import {initialChoices, type Choice} from './plan-draft';
import type {Plan, Result, Task, Vehicle} from './plan-types';
import {manualDefaultSeconds, manualMaxSeconds} from './plan-budget';
import {noLocks, type Locks} from './schedule-types';

export type Frame = {
  choices: Record<string, Choice>; locks: Locks; note:string; optimize:boolean; budget:number;
};
export type History = {frame:Frame; past:Frame[]; future:Frame[]; records:string[]};
export function baseline(result:Result):Frame {
  return {choices:initialChoices(result), locks:result.algorithm.locks??noLocks(), note:'', optimize:false, budget:manualDefaultSeconds};
}

export function storageKey(plan:Plan, account:string, group?:string) {
  return 'suka.dispatch.v1.'+JSON.stringify([account,plan.input.delivery_date,group??'',plan.id,plan.content_hash]);
}

// Persist the latest edits and short operation log only. Rebuild prices, timings and paths on demand.
export function readDraft(key:string|undefined, base:Frame, tasks:Task[], vehicles:Vehicle[]):History {
  const empty={frame:base, past:[], future:[], records:[]};
  if(!key)return empty;
  try {
    const saved=localStorage.getItem(key);
    if(!saved)return empty;
    const {frame,records}:{frame:Frame;records:string[]}=JSON.parse(saved);
    const cars=new Set(vehicles.map(v=>v.id)), ids=new Set(tasks.map(t=>t.id));
    const modes=new Set([...cars,'common','unassigned','dedicated_auto']);
    if(!Array.isArray(records)||!records.every(s=>typeof s==='string')||
       typeof frame.note!=='string'||frame.note.length>240||typeof frame.optimize!=='boolean'||
       !Number.isInteger(frame.budget)||frame.budget<1||frame.budget>manualMaxSeconds||
       Object.keys(frame.choices).length!==ids.size||tasks.some(t=>{
         const c=frame.choices[t.id];
         return !c||!modes.has(c.mode)||!Number.isSafeInteger(c.order)||c.order<1;
       }))return empty;
    for(const field of ['vehicle','order','routes','mode'] as const){
      const values=frame.locks[field], allowed=field==='routes'?cars:ids;
      if(!Array.isArray(values)||!values.every(id=>allowed.has(id)))return empty;
    }
    return {frame,records:records.slice(-50),past:[base],future:[]};
  }catch{return empty;}
}
export function saveDraft(key:string|undefined, history:History, dirty:boolean) {
  if(!key)return false;
  try {
    if(dirty)localStorage.setItem(key,JSON.stringify({frame:history.frame,records:history.records}));
    else localStorage.removeItem(key);
    return true;
  }catch{return false;}
}

export function changedLines(routes:{vehicle_id:string;task_ids:string[]}[],result:Result) {
  const changed=new Set<string>(), previous=new Map(result.routes.map(row=>[row.vehicle_id,row.task_ids]));
  for(const {vehicle_id,task_ids} of routes){
    const old=previous.get(vehicle_id);
    if(!old||old.length!==task_ids.length||old.some((item,i)=>item!==task_ids[i]))changed.add(vehicle_id);
    previous.delete(vehicle_id);
  }
  for(const vehicle of previous.keys())changed.add(vehicle);
  return changed;
}
