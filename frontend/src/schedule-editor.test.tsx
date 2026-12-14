import React from 'react';
import {beforeEach, expect, it, vi} from 'vitest';
import {fireEvent, render, screen, waitFor} from '@testing-library/react';
import {PlanPanel} from './plan-panel';
import {ScheduleCompare} from './schedule-compare';
import {ScheduleMap} from './schedule-map';
import {baseline,readDraft,storageKey} from './schedule-draft';
import {taskList} from './plan-draft';
import type {Plan, Result} from './plan-types';
import type {DayData} from './demand-panel';
import type {LocationMapProps} from './location-map';

const api=vi.hoisted(()=>vi.fn());
const map=vi.hoisted(()=>vi.fn());
vi.mock('./api',()=>({api}));
vi.mock('./location-map',()=>({LocationMap:(props:LocationMapProps)=>{map(props);return null;}}));
const day='2026-12-04';
const demand={input_fingerprint:'f',latest_snapshot:{id:'s',version:1,input_changed:false}} as DayData;
const result:Result={
  common:[{task_id:'a',pieces:5,reason:'共配',fee:'5'}],routes:[],unassigned:[],total_fee:'5.00',fees_complete:true,
  confirmable:false,road_source:'COMMON_ONLY',algorithm:{mode:'MANUAL',stop_reason:'MANUAL_RECALCULATED'},
  check:{valid:true,used_vehicles:0,task_count:1,total_pieces:5,issues:[],common_fee:'5',dedicated_fee:'0'}
};
const plan:Plan={
  id:'p2',version:2,route_mode:'TRUCK',root_version:1,road_provider:'AMAP',verification_status:'COMMON_ONLY',
  input_changed:false,input_fingerprint:'f',status:'DRAFT',content_hash:'immutable',note:'',created_by:'test',
  snapshot_id:'s',snapshot_version:1,valid:true,confirmable:false,total_fee:'5.00',road_source:'COMMON_ONLY',created_at:day,
  input:{delivery_date:day,warehouses:[],tasks:[{id:'a',code:'A',name:'甲店',warehouse_id:'W',pieces:5,common_unit_price:'1'}],
    vehicles:[{id:'v',max_pieces:8,plate:'车01',warehouse_id:'W',available:true}]},result
};
const prior={...plan,version:1,id:'p1',route_mode:'DRIVING'};
const mode={available:true,notice:'已开启',live_calls_enabled:true,truck_key_configured:true,qps:2};
const cap={road_provider:'AMAP',route_mode:'DRIVING',road_source:'LIVE',route_modes:{DRIVING:mode,TRUCK:mode}};
const props={day,demand,accountId:'test-a',groupId:'g',notify:()=>{}};
const click=(name:string)=>fireEvent.click(screen.getByRole('button',{name}));
const choose=(label:string,value:string)=>fireEvent.change(screen.getByLabelText(label),{target:{value}});
const choice=()=>screen.getByLabelText('配送安排 A') as HTMLSelectElement;
const post=()=>api.mock.calls.find(([url,method])=>url==='/planning/jobs'&&method==='POST')?.[2];
beforeEach(()=>{
  localStorage.clear();api.mockReset();
  api.mockImplementation(async(path:string,method='GET')=>{
    if(path==='/planning/capabilities')return cap;
    if(path.includes('/plans?'))return {items:[plan,prior],total:2,head_version:2};
    if(path==='/planning/plans/p2')return plan;
    if(path==='/planning/plans/p1')return prior;
    if(path.endsWith('/preview'))return {result,changed_vehicle_ids:['v']};
    if(path.includes('/jobs'))return method==='POST'?{id:'j',status:'FAILED'}:{items:[]};
    throw Error('unexpected '+path);
  });
});
async function edit(){
  const page=render(<PlanPanel {...props}/>);
  await screen.findByRole('heading',{name:'方案 V2'});
  click('人工调整');
  return page;
}

it('只有总规划发送路径选择，调整全共配版本后切换下拉框不覆盖继承方式',async()=>{
  await edit();
  expect(screen.getAllByLabelText('路径规划方式')).toHaveLength(1);
  choose('路径规划方式','TRUCK');choose('配送安排 A','v');choose('路径规划方式','DRIVING');
  expect(screen.getByText(/货车路径规划 · 继承自总规划 V1/)).toBeTruthy();
  click('局部试算');await screen.findByText(/局部试算 · 涉及 1 条/);
  const trial=api.mock.calls.find(([path])=>path.endsWith('/preview'))![2];
  expect(trial).not.toHaveProperty('route_mode');expect(post()).toBeUndefined();
  expect(trial.draft.routes).toEqual([{vehicle_id:'v',task_ids:['a']}]);
  click('优化剩余线路');
  await waitFor(()=>expect(post()).toMatchObject({kind:'MANUAL',parent_id:'p2',optimize_remaining:true,locks:trial.locks}));
  expect(post()).not.toHaveProperty('route_mode');
});

it('总规划显式提交下拉选择，不提交人工分车和来源版本',async()=>{
  render(<PlanPanel {...props}/>);
  await screen.findByRole('heading',{name:'方案 V2'});
  choose('路径规划方式','TRUCK');click('开始规划');
  await waitFor(()=>expect(post()).toMatchObject({kind:'OPTIMIZE',route_mode:'TRUCK',road_provider:'AMAP'}));
  expect(post()).not.toHaveProperty('parent_id');expect(post()).not.toHaveProperty('draft');
});

it('切版、撤销、重做和恢复本机草稿按操作人和方案隔离',async()=>{
  const page=await edit();
  choose('配送安排 A','v');click('撤销');expect(choice().value).toBe('common');
  click('重做');expect(choice().value).toBe('v');
  choose('人工调整来源版本','p1');
  await screen.findByRole('heading',{name:'方案 V1'});
  expect(choice().value).toBe('common');
  choose('人工调整来源版本','p2');await screen.findByText('已恢复本机草稿');
  expect(choice().value).toBe('v');
  page.rerender(<PlanPanel {...props} accountId="test-b"/>);
  await screen.findByRole('heading',{name:'方案 V2'});click('人工调整');
  expect(choice().value).toBe('common');
  page.unmount();await edit();expect(choice().value).toBe('v');
  click('还原调整前');expect(choice().value).toBe('common');
  expect(localStorage.getItem(storageKey(plan,'test-a','g'))).toBeNull();
});

it('试算异常保留草稿与来源，不创建正式任务',async()=>{
  await edit();
  choose('配送安排 A','v');
  api.mockRejectedValueOnce(Error('货车服务鉴权失败'));
  click('局部试算');await screen.findByText('货车服务鉴权失败');
  expect(choice().value).toBe('v');expect(post()).toBeUndefined();
  expect(screen.queryByLabelText('调整指标对比')).toBeNull();
});

it('禁用的能力只阻止对应路径，不能被总规划的另一种选择绕过',async()=>{
  const saved=api.getMockImplementation()!;
  api.mockImplementation(async(path:string)=>path==='/planning/capabilities'?
    {...cap,route_modes:{...cap.route_modes,TRUCK:{...mode,available:false,notice:'货车调用未开启'}}}:saved(path));
  await edit();
  expect(screen.getByRole('button',{name:'开始规划'}).hasAttribute('disabled')).toBe(false);
  expect(screen.getByRole('button',{name:'开始核算'}).hasAttribute('disabled')).toBe(true);
  choose('路径规划方式','TRUCK');
  expect(screen.getByRole('button',{name:'开始规划'}).hasAttribute('disabled')).toBe(true);
  choose('人工调整来源版本','p1');await screen.findByRole('heading',{name:'方案 V1'});
  expect(screen.getByRole('button',{name:'开始核算'}).hasAttribute('disabled')).toBe(false);
});

it('旧版来源不明和失效草稿都不能套用新路线',async()=>{
  const saved=api.getMockImplementation()!;
  api.mockImplementation(async(path:string)=>path==='/planning/plans/p2'?{...plan,route_mode:null}:saved(path));
  await edit();
  expect(screen.getByText(/无法确认历史方案的路径方式/)).toBeTruthy();
  expect(screen.getByRole('button',{name:'局部试算'}).hasAttribute('disabled')).toBe(true);
  const base=baseline(result);
  const key=storageKey(plan,'x');
  localStorage.setItem(key,JSON.stringify({frame:{...base,choices:{a:{mode:'deleted',order:1}}},records:[]}));
  expect(readDraft(key,base,taskList(plan.input),plan.input.vehicles).frame).toBe(base);
});

it('缺价不计算整单差额，超时按门店去重',()=>{
  const after={...result,total_fee:'1',fees_complete:false,check:{...result.check,
    issues:['LATEST_ARRIVAL','BUSINESS_CLOSED'].map(code=>({code,task_id:'a',message:'迟到'}))}};
  render(<ScheduleCompare before={result} after={after} vehicles={[]}/>);
  expect(screen.getByText('已核算小计')).toBeTruthy();
  expect(screen.queryByText('-4.00元')).toBeNull();
  expect(screen.getByText('+1家')).toBeTruthy();
});

it('待试算路线仅保留旧轨迹，试算后同时展示新旧路线并联动专线、框选去重',()=>{
  const base={...result,routes:[{vehicle_id:'v',task_ids:['a'],segments:[{source:'DRIVING',verified:false,crs:'GCJ02',
    polyline:[[121,31],[121.01,31.1]]}]}]} as Result;
  const options={input:plan.input,result:base,choices:{a:{mode:'v',order:1}},tasks:taskList(plan.input),
    selected:['a'],onSelect:vi.fn(),vehicleId:'',onVehicle:vi.fn(),changed:new Set(['v'])};
  const view=render(<ScheduleMap {...options}/>);
  const latest=()=>map.mock.calls.at(-1)![0] as LocationMapProps;
  expect(latest().lines?.map(l=>l.previous)).toEqual([true]);
  view.rerender(<ScheduleMap {...options} preview={base}/>);
  expect(latest().lines?.map(l=>l.previous)).toEqual([true,false]);
  latest().lines![1].onPick!();expect(options.onVehicle).toHaveBeenCalledWith('v');
  latest().onBoxSelect!(['a','b']);expect(options.onSelect).toHaveBeenCalledWith(['a','b']);
});

it('从核算后的版本继续调整时保留人工锁定条件',()=>{
  const locks={mode:['a'],routes:[],order:[],vehicle:[]};
  expect(baseline({...result,algorithm:{...result.algorithm,locks}}).locks).toEqual(locks);
});

it('存储不可用时仍能编辑，并保护未保存内容',async()=>{
  const setItem=vi.spyOn(Storage.prototype,'setItem').mockImplementation(()=>{throw new Error('storage blocked');});
  try{
    await edit();choose('配送安排 A','v');
    expect(screen.getByText(/浏览器无法保存草稿/)).toBeTruthy();
    const leave=new Event('beforeunload',{cancelable:true});
    window.dispatchEvent(leave);
    expect(leave.defaultPrevented).toBe(true);
    expect(choice().value).toBe('v');
  }finally{setItem.mockRestore();}
});
