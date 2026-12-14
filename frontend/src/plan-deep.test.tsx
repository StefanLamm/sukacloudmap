import React from 'react';
import {act,fireEvent,render,screen,waitFor,within} from '@testing-library/react';
import {beforeEach,expect,it,vi} from 'vitest';
import {PlanPanel} from './plan-panel';
import type {DayData} from './demand-panel';

const mock=vi.hoisted(()=>({api:vi.fn()}));
vi.mock('./api',()=>({api:mock.api}));
vi.mock('./location-map',()=>({LocationMap:()=>null}));
const day='2026-11-13';
const demand={input_fingerprint:'F',latest_snapshot:{id:'S',version:1,input_changed:false}} as DayData;
const tiers=[
 {budget_seconds:1000,label:'基础规划',wall:2800},
 {budget_seconds:2000,label:'进阶规划',wall:3800},
 {budget_seconds:3000,label:'复杂规划',wall:4800},
];
const cap={road_source:'LIVE',route_mode:'DRIVING',live_calls_enabled:true,truck_key_configured:true,max_calls:null,qps:3,automatic_workflow:'DEEP_PORTFOLIO',default_budget_seconds:1000,planning_budget_options:tiers.map(({budget_seconds,label})=>({budget_seconds,label})),automatic_road_verification:true,wall_wait_policy:{extra_compute_multiplier:2,extra_min_seconds:120,extra_max_seconds:1800,includes_queue:true,includes_road_wait:true}};
const result={routes:[],common:[{task_id:'A',pieces:10,fee:'70.00',reason:'共配'}],unassigned:[],total_fee:'70.00',fees_complete:true,confirmable:false,road_source:'COMMON_ONLY',check:{valid:true,task_count:1,total_pieces:10,used_vehicles:0,dedicated_fee:'0.00',common_fee:'70.00',issues:[]},algorithm:{mode:'DAILY_DEEP_PORTFOLIO',stop_reason:'DEEP_COMPLETED',optimality_proven:false,final_validation:{mode:'COMMON_ONLY_VALIDATED',fresh:false,selected_segments:0}}};
const plan={id:'P',snapshot_id:'S',snapshot_version:1,version:1,status:'DRAFT',input_changed:false,input_fingerprint:'F',created_at:day+'T08:00:00+08:00',created_by:'测试',total_fee:'70.00',valid:true,road_source:'COMMON_ONLY',input:{delivery_date:day,warehouses:[],vehicles:[],tasks:[{id:'A',code:'A',name:'甲店',pieces:10,warehouse_id:'W',common_unit_price:'7'}]},result};
beforeEach(()=>{
 mock.api.mockReset();mock.api.mockImplementation(async(path:string)=>{
  if(path==='/planning/capabilities')return cap;
  if(path.includes('/plans?'))return {items:[],total:0,head_version:0};
  if(path.startsWith('/planning/days/')&&path.includes('/jobs'))return {items:[]};
  throw Error('Unexpected '+path);
 });
});

it.each(tiers)('新分组选择 $label 后按 $budget_seconds 秒开始深度规划',async({label,budget_seconds,wall})=>{
 const initial=mock.api.getMockImplementation()!;
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>path==='/planning/jobs'&&method==='POST'?
  {id:'J',kind:'OPTIMIZE',status:'QUEUED',budget_seconds,wall_budget_seconds:wall+15,cancel_requested:false,plan_id:null}:initial(path,method,body));
 render(<PlanPanel day={day} groupId="G" demand={demand} notify={()=>{}}/>);
 await screen.findByText(/搜索、核算和复核均使用本轮高德回执/);
 const picker=screen.getByRole('group',{name:'优化计算时限'});
 const radios=within(picker).getAllByRole<HTMLInputElement>('radio');
 expect(radios.map(radio=>radio.value)).toEqual(['1000','2000','3000']);
 expect(radios.map(radio=>radio.checked)).toEqual([true,false,false]);
 expect(picker.getAttribute('aria-describedby')).toBeTruthy();
 const selected=within(picker).getByRole<HTMLInputElement>('radio',{name:new RegExp(label+'.*'+budget_seconds)});
 if(!selected.checked)fireEvent.click(selected);
 expect(radios.filter(radio=>radio.checked)).toEqual([selected]);
 expect(screen.getByText(new RegExp(`优化计算上限 ${budget_seconds} 秒；总等待上限 ${wall} 秒（含排队、道路及复核）`))).toBeTruthy();
 expect(screen.queryByLabelText('规划道路参考方式')).toBeNull();

 fireEvent.click(screen.getByRole('button',{name:'开始规划'}));
 await screen.findByText('任务等待执行');
 const payload=mock.api.mock.calls.find(c=>c[0]==='/planning/jobs'&&c[1]==='POST')![2];
 expect(payload).toMatchObject({snapshot_id:'S',group_id:'G',expected_head:0,kind:'OPTIMIZE',budget_seconds,call_limit:null,seed:0});
 expect(payload).not.toHaveProperty('wall_budget_seconds');
 expect(payload).not.toHaveProperty('road_provider');
 expect(payload).not.toHaveProperty('refresh_roads');
 expect(payload).not.toHaveProperty('draft');
 expect(within(screen.getByRole('status')).getByText(new RegExp(`优化计算上限 ${budget_seconds} 秒；总等待上限 ${wall+15} 秒`))).toBeTruthy();
 expect((picker as HTMLFieldSetElement).disabled).toBe(true);
});

it.each([
 {label:'旧版',options:undefined},
 {label:'无效档位',options:[null,{budget_seconds:2000,label:'进阶规划'},{budget_seconds:'3000',label:'复杂规划'}]},
])('$label 能力返回仍提供默认三档',async({options:planning_budget_options})=>{
 const initial=mock.api.getMockImplementation()!;
 mock.api.mockImplementation(async(path:string,method='GET')=>path==='/planning/capabilities'?{...cap,default_budget_seconds:300,planning_budget_options}:initial(path,method));
 render(<PlanPanel day={day} groupId="G" demand={demand} notify={()=>{}}/>);
 await screen.findByText(/搜索、核算和复核均使用本轮高德回执/);
 const picker=within(screen.getByRole('group',{name:'优化计算时限'}));
 expect(picker.getByRole<HTMLInputElement>('radio',{name:/基础规划.*1000/}).checked).toBe(true);
 expect(picker.getByRole<HTMLInputElement>('radio',{name:/进阶规划.*2000/}).checked).toBe(false);
 expect(picker.getByRole<HTMLInputElement>('radio',{name:/复杂规划.*3000/}).checked).toBe(false);
});

it('已有方案再次规划使用所选档位和当前版本',async()=>{
 const initial=mock.api.getMockImplementation()!;
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>{
  if(path.includes('/plans?'))return {items:[plan],total:1,head_version:1};
  if(path==='/planning/plans/P')return plan;
  if(path==='/planning/jobs'&&method==='POST')return {id:'J',kind:'OPTIMIZE',status:'COMPLETED'};
  return initial(path,method,body);
 });
 render(<PlanPanel day={day} groupId="G" demand={demand} notify={()=>{}}/>);
 await screen.findByRole('heading',{name:'方案 V1'});
 fireEvent.click(screen.getByRole('radio',{name:/复杂规划.*3000/}));
 fireEvent.click(screen.getByRole('button',{name:'开始规划'}));
 await waitFor(()=>expect(mock.api.mock.calls.find(c=>c[0]==='/planning/jobs'&&c[1]==='POST')?.[2]).toMatchObject({
  snapshot_id:'S',group_id:'G',expected_head:1,kind:'OPTIMIZE',budget_seconds:3000,
 }));
});

it('显示服务端实际阶段、轮次、起点和参考费用，并允许取消',async()=>{
 const initial=mock.api.getMockImplementation()!;let cancelled=false;
 const running=()=>({id:'J',kind:'OPTIMIZE',status:'RUNNING',budget_seconds:900,wall_budget_seconds:777,cancel_requested:cancelled,plan_id:null,error_message:null,
  progress:{stage:'MULTI_START',message:'正在比较不同专车与共配组合',round_index:2,round_total:6,seed:17,best_fee:'62.50',elapsed_seconds:125.9,candidate_count:217}});
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>{
  if(path.startsWith('/planning/days/')&&path.includes('/jobs'))return {items:[running()]};
  if(path==='/planning/jobs/J/cancel'){cancelled=true;return {cancel_requested:true};}
  if(path==='/planning/jobs/J')return running();
  return initial(path,method,body);
 });
 render(<PlanPanel day={day} groupId="G" demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText('深度规划 · 多轮搜索')).toBeTruthy();
 expect(screen.getByText('正在比较不同专车与共配组合')).toBeTruthy();
 expect(screen.getByText('第 2 / 6 轮 · 搜索起点 17')).toBeTruthy();
 expect(screen.getByRole('timer').textContent).toBe('已用 2分5秒');
 expect(screen.queryByText(/已比较.*候选线路/)).toBeNull();
 expect(screen.getByText('当前参考最低费用 ¥62.50')).toBeTruthy();
 expect(screen.getByText('道路复核后确认最终报价')).toBeTruthy();
 const limits=within(screen.getByRole('status'));
 expect(limits.getByText(/优化计算上限 900 秒；总等待上限 777 秒（含排队、道路及复核）/)).toBeTruthy();
 expect(screen.getByRole<HTMLInputElement>('radio',{name:/基础规划.*1000/}).checked).toBe(true);
 expect(limits.queryByText(/优化计算上限 1000 秒/)).toBeNull();
 expect(screen.queryByText(/道路排队另计/)).toBeNull();
 expect(screen.getByText('多轮搜索').getAttribute('aria-current')).toBe('step');
 fireEvent.click(screen.getByRole('button',{name:'取消任务'}));
 expect(await screen.findByText('正在停止，检查可保留的已验证结果')).toBeTruthy();
 expect((screen.getByRole('button',{name:'正在停止'}) as HTMLButtonElement).disabled).toBe(true);
 expect(screen.getByText('通过完整校验的结果才会保留为草稿；未完成核验的候选不会保存。')).toBeTruthy();
 expect(mock.api.mock.calls.some(c=>c[0]==='/planning/jobs/J/cancel'&&c[1]==='POST')).toBe(true);
});

it('从任务受理时计时，轮询暂停或阶段变化时继续前进，完成后停止计时', async () => {
 vi.useFakeTimers();
 vi.setSystemTime(new Date('2030-01-01T00:00:00Z'));
 const initial = mock.api.getMockImplementation()!;
 const queued = {
  id: 'J', kind: 'OPTIMIZE', status: 'QUEUED', cancel_requested: false,
  plan_id: null, error_message: null, created_at: '2026-11-13T08:00:00+08:00',
  server_now: '2026-11-13T00:00:02Z',
 };
 const running = {
  ...queued, status: 'RUNNING', server_now: '2026-11-13T00:00:03Z',
  progress: {stage: 'ROAD_VALIDATION', elapsed_seconds: 0.5, candidate_count: 10000},
 };
 let answerPoll: ((value: typeof queued) => void) | undefined;
 mock.api.mockImplementation(async (path: string, method = 'GET') => {
  if (path.startsWith('/planning/days/') && path.includes('/jobs')) return {items: [queued]};
  if (path === '/planning/jobs/J') return new Promise(resolve => {answerPoll = resolve;});
  return initial(path, method);
 });
 const view = render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 try {
  await act(async () => {});
  expect(screen.getByText('任务等待执行')).toBeTruthy();
  expect(screen.getByRole('timer').textContent).toBe('已用 2秒');

  await act(async () => {await vi.advanceTimersByTimeAsync(2200);});
  expect(screen.getByRole('timer').textContent).toBe('已用 4秒');

  await act(async () => answerPoll!(running));
  expect(screen.getByText('深度规划 · 道路复核与修复')).toBeTruthy();
  expect(screen.getByRole('timer').textContent).toBe('已用 4秒');
  expect(screen.queryByText(/10000 条候选线路/)).toBeNull();

  await act(async () => {await vi.advanceTimersByTimeAsync(1000);});
  expect(screen.getByRole('timer').textContent).toBe('已用 5秒');
  await act(async () => answerPoll!({...queued, status: 'COMPLETED'}));
  expect(screen.queryByRole('timer')).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
 } finally {
  view.unmount();
  vi.useRealTimers();
 }
});

it('迟到的任务列表不会清除新提交的任务，轮询超时后仍继续计时并查询结果', async () => {
 vi.useFakeTimers();
 const initial = mock.api.getMockImplementation()!;
 const started = {
  id: 'NEW', kind: 'OPTIMIZE', status: 'QUEUED', cancel_requested: false,
  plan_id: null, error_message: null, created_at: '2026-11-13T08:00:00+08:00',
  server_now: '2026-11-13T08:00:00+08:00',
 };
 let finishList: ((value: {items: typeof started[]}) => void) | undefined;
 let polls = 0;
 mock.api.mockImplementation(async (path: string, method = 'GET', body?: unknown, signal?: AbortSignal) => {
  if (path.startsWith('/planning/days/') && path.includes('/jobs')) return new Promise(resolve => {finishList = resolve;});
  if (path === '/planning/jobs' && method === 'POST') return started;
  if (path === '/planning/jobs/NEW') {
   if (++polls === 1) return new Promise((_, reject) => {
    signal!.addEventListener('abort', () => reject(new DOMException('Aborted', 'AbortError')), {once: true});
   });
   return {...started, status: 'COMPLETED'};
  }
  return initial(path, method, body);
 });
 const view = render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 try {
  await act(async () => {});
  await act(async () => fireEvent.click(screen.getByRole('button', {name: '开始规划'})));
  expect(screen.getByRole('timer').textContent).toBe('已用 0秒');
  await act(async () => finishList!({items: []}));
  expect(screen.getByText('任务等待执行')).toBeTruthy();
  await act(async () => {await vi.advanceTimersByTimeAsync(10500);});
  expect(polls).toBe(1);
  expect(screen.getByRole('timer').textContent).toBe('已用 10秒');
  await act(async () => {await vi.advanceTimersByTimeAsync(500);});
  expect(polls).toBe(2);
  expect(screen.queryByRole('timer')).toBeNull();
  expect(vi.getTimerCount()).toBe(0);
 } finally {
  view.unmount();
  vi.useRealTimers();
 }
});

it.each([
 ['FRESH_DRIVING_VALIDATED',true,'已按本轮高德道路复核并重新报价'],
 ['OFFLINE_REFERENCE_VALIDATED',false,'已用已有道路参考复核，未实时更新道路'],
 ['FIXTURE_VALIDATED',false,'固定道路已复核，仅供隔离测试'],
 ['COMMON_ONLY_VALIDATED',false,'全共配方案已复核，无专车道路调用'],
])('深度结果按真实%s状态描述最终道路证明',async(mode,fresh,label)=>{
 const initial=mock.api.getMockImplementation()!;
 const shown={...plan,result:{...result,algorithm:{...result.algorithm,distinct_route_count:10000,total_wait_elapsed_seconds:123.5,final_validation:{mode,fresh,selected_segments:0}}}};
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>{
  if(path.includes('/plans?'))return {items:[shown],total:1,head_version:1};
  if(path==='/planning/plans/P')return shown;
  return initial(path,method,body);
 });
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText(label)).toBeTruthy();
 expect(screen.getByText(/日常深度规划 · 多轮搜索与联合选优/)).toBeTruthy();
 expect(screen.getByText(/未证明全局最低/)).toBeTruthy();
 expect(screen.getByText(/本次任务用时 2分3秒/)).toBeTruthy();
 expect(screen.queryByText(/10000 条候选线路/)).toBeNull();
 if(!fresh)expect(screen.queryByText('已按本轮高德道路复核并重新报价')).toBeNull();
});

it('人工核算任务保留原说明，不显示自动多轮进度',async()=>{
 const initial=mock.api.getMockImplementation()!;
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>path.startsWith('/planning/days/')&&path.includes('/jobs')?{items:[{id:'J',kind:'MANUAL',status:'RUNNING',budget_seconds:45,cancel_requested:false,plan_id:null,error_message:null}]}:path==='/planning/jobs/J'?{id:'J',kind:'MANUAL',status:'RUNNING',budget_seconds:45,cancel_requested:false,plan_id:null,error_message:null}:initial(path,method,body));
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText('正在核算人工方案的里程、时序和费用')).toBeTruthy();
 expect(screen.queryByRole('list',{name:'深度规划阶段'})).toBeNull();
 expect(screen.getByText(/优化计算上限 45 秒；总等待上限 165 秒（含排队、道路及复核）/)).toBeTruthy();
});

it('外部算路关闭时说明新专车道路无法核算',async()=>{
 const initial=mock.api.getMockImplementation()!;
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>path==='/planning/capabilities'?{...cap,live_calls_enabled:false}:initial(path,method,body));
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText('当前入口未开放高德算路，无法核算新专车道路。')).toBeTruthy();
 expect(screen.queryByText(/搜索、核算和复核均使用本轮高德回执/)).toBeNull();
});

it.each([
 {lower_bound:'50.00',absolute_gap:'20.00',cost_optimal:false,expected:'整单费用下界 ¥50.00 · 距下界 ¥20.00'},
 {lower_bound:'70.00',absolute_gap:'0.00',cost_optimal:true,expected:'已达到本单费用下界 ¥70.00'},
])('结果页显示本次输入的费用界与实际取路峰值 $lower_bound',async({expected,...certificate})=>{
 const initial=mock.api.getMockImplementation()!;
 const shown={...plan,result:{...result,algorithm:{...result.algorithm,cost_certificate:certificate,
   first_complete_total_wait_seconds:2.4,road_stats:{calls:60,cache_hits:5,dispatch_peak_one_second:26}}}};
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>{
   if(path.includes('/plans?'))return {items:[shown],total:1,head_version:1};
   if(path==='/planning/plans/P')return shown;
   return initial(path,method,body);
 });
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 const line=await screen.findByText(content=>content.includes(expected));
 expect(line.textContent).toContain('首份完整候选用时 2秒');
 expect(line.textContent).toContain('本任务请求峰值 26 次/秒');
});

it('历史低价、复核范围、差额、道路状态与首解各自按本轮记录展示',async()=>{
 const initial=mock.api.getMockImplementation()!;
 const history={latest_version:3,latest_fee:'110.00',verified_min_fee:'70.00',verified_min_version:2,
  current_fee:'70.00',delta_latest:'-40.00',delta_verified:'0.00',adopted_version:2,
  eligible:3,submitted:3,verified:2,skipped:0,failed:1,partial:true,
  versions:[{version:1,status:'FAILED',reason:'车辆已停用',saved_fee:'50.00',verified_fee:null}]};
 const shown={...plan,result:{...result,algorithm:{...result.algorithm,history,
  first_complete_total_wait_seconds:3,first_verified_total_wait_seconds:4}}};
 mock.api.mockImplementation(async(path:string)=>path.includes('/plans?')?{items:[shown],total:1,head_version:1}:
   path==='/planning/plans/P'?shown:initial(path));
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText(/已复核范围内最低 V2/)).toBeTruthy();
 for(const text of [/快照关系未记录，账面差额 · 减少 ¥40.00/,/较复核基准 · 持平/,/车辆已停用/,/首次独立复核通过 4秒/,/首份完整候选用时 3秒/,/整单费用下界未取得/,/^全共配方案$/]){
   expect(screen.getByText(text)).toBeTruthy();
 }
 expect(screen.queryByText('¥0.00')).toBeNull();
});

it('进度断线后从已确认游标续读，不再载入请求和结果详情',async()=>{
 const {pollProgress}=await import('./plan-progress');
 const job={id:'J',kind:'OPTIMIZE',status:'RUNNING',cancel_requested:false,error_message:null,plan_id:null,progress_cursor:7};
 const signal=new AbortController().signal;
 mock.api.mockRejectedValueOnce(new Error('断线'))
  .mockResolvedValueOnce({...job,cursor:8,has_more:true,items:[{progress:{stage:'SAVING'}}]})
  .mockResolvedValueOnce({...job,cursor:9,has_more:false,items:[{progress:{stage:'COMPLETE'}}]});
 await expect(pollProgress(job,signal)).rejects.toThrow('断线');
 const resumed=await pollProgress(job,signal);
 expect(resumed.progress_cursor).toBe(9);
 expect(resumed.progress?.stage).toBe('COMPLETE');
 expect(mock.api.mock.calls.map(c=>c[0])).toEqual([7,7,8].map(n=>'/planning/jobs/J/progress?after='+n));
});

it.each([
 {eligible:0,failed:0,label:'无历史版本，本轮没有可比较的历史费用。'},
 {eligible:1,failed:1,label:'历史整单复核未通过'},
 {eligible:1,failed:0,label:'未完成历史整单复核'},
])('区分无历史、未送审与失败 $label',async({eligible,failed,label})=>{
 const initial=mock.api.getMockImplementation()!;
 const history={latest_version:eligible||null,latest_fee:eligible?'100.00':null,latest_same_snapshot:false,
  saved_fee_difference:eligible?'-30.00':null,latest_input_changes:['订单件数或出货仓变化','报价或区域附加费变化'],
  verified_min_fee:null,verified_min_version:null,current_fee:'70.00',delta_verified:null,adopted_version:null,
  eligible,submitted:failed,verified:0,skipped:eligible-failed,failed,partial:!!eligible,versions:[]};
 const shown={...plan,result:{...result,algorithm:{...result.algorithm,history,cost_candidate_pool_optimal:true}}};
 mock.api.mockImplementation(async(path:string)=>path.includes('/plans?')?{items:[shown],total:1,head_version:1}:
  path==='/planning/plans/P'?shown:initial(path));
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText(label)).toBeTruthy();
 expect(screen.queryByText(/节省 ¥/)).toBeNull();
 expect(screen.getByText(/仅证明在选线器收到的候选集中费用最低/)).toBeTruthy();
 if(eligible){
   expect(screen.getByText(/跨快照账面差额 · 减少 ¥30.00/)).toBeTruthy();
   expect(screen.getByText(/订单件数或出货仓变化、报价或区域附加费变化/)).toBeTruthy();
 }
});

it.each([
 {road_provider:'TENCENT',provider:'腾讯',route_mode:'DRIVING',saved:'BAIDU',savedName:'百度',manual:false},
 {road_provider:'BAIDU',provider:'百度',route_mode:'TRUCK',saved:'TENCENT',savedName:'腾讯',manual:true},
 {road_provider:'BAIDU',provider:'百度',route_mode:'DRIVING',saved:undefined,savedName:'高德',manual:false},
])('$provider 新任务使用当前服务，历史核价和轨迹保留 $savedName 来源',async({road_provider,provider,route_mode,saved,savedName,manual})=>{
 const initial=mock.api.getMockImplementation()!;
 const shown={...plan,result:{...result,road_source:'DRIVING',algorithm:{...result.algorithm,road_provider:saved,
  final_validation:{mode:'FRESH_DRIVING_VALIDATED',fresh:true,selected_segments:1}}}};
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>{
  if(path==='/planning/capabilities')return {...cap,road_provider,route_mode};
  if(path.includes('/plans?'))return {items:[shown],total:1,head_version:1};
  if(path==='/planning/plans/P')return shown;
  if(path==='/planning/jobs'&&method==='POST')return {id:'J',kind:manual?'MANUAL':'OPTIMIZE',status:'COMPLETED'};
  return initial(path,method,body);
 });
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 await screen.findByText('已按本轮'+savedName+'道路复核并重新报价');
 expect(screen.getByText('搜索、核算和复核均使用本轮'+provider+'回执。道路等待计入总等待上限。')).toBeTruthy();
 expect(screen.getByLabelText(provider+'算路调用上限').textContent).toBe('无限制');
 fireEvent.click(screen.getByRole('button',{name:'地图与行驶轨迹'}));
 expect(screen.getByText(new RegExp('按配送顺序展示'+savedName+'道路轨迹'))).toBeTruthy();
 expect(screen.getByText(new RegExp('请使用'+provider+'算路重新规划或重算'))).toBeTruthy();
 if(manual)fireEvent.click(screen.getByRole('button',{name:'人工调整'}));
 fireEvent.click(screen.getByRole('button',{name:manual?'开始核算':'开始规划'}));
 await waitFor(()=>expect(mock.api.mock.calls.find(c=>c[0]==='/planning/jobs'&&c[1]==='POST')?.[2])
   .toMatchObject({kind:manual?'MANUAL':'OPTIMIZE',road_provider}));
});

it('缺少腾讯服务端密钥时明确提示管理员设置，避免提交算路任务',async()=>{
 const initial=mock.api.getMockImplementation()!;
 mock.api.mockImplementation(async(path:string,method='GET')=>path==='/planning/capabilities'?
   {...cap,road_provider:'TENCENT',truck_key_configured:false}:initial(path,method));
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText(/腾讯地图缺少服务端密钥/)).toBeTruthy();
 expect(screen.getByRole('button',{name:'开始规划'}).hasAttribute('disabled')).toBe(true);
 expect(screen.queryByText(/本轮高德回执/)).toBeNull();
});

it('另一页面切换接口后更新算路服务，迟到的旧能力响应不能覆盖新服务', async()=>{
 let channel: BroadcastChannel | undefined;
 vi.stubGlobal('BroadcastChannel',class {
   constructor() { channel = this as unknown as BroadcastChannel; }
   close() {}
 });
 const initial=mock.api.getMockImplementation()!;
 let finish:((value:unknown)=>void)|undefined;
 mock.api.mockImplementation(async(path:string,method='GET')=>{
   if(path==='/planning/capabilities'){
     if(!finish)return new Promise(resolve=>{finish=resolve;});
     return {...cap,road_provider:'BAIDU'};
   }
   return initial(path,method);
 });
 const view=render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 try {
   expect(screen.getByRole('button',{name:'开始规划'}).hasAttribute('disabled')).toBe(true);
   await act(async()=>channel!.onmessage!(new MessageEvent('message',{data:'applied'})));
   expect(await screen.findByLabelText('百度算路调用上限')).toBeTruthy();
   await act(async()=>finish!({...cap,road_provider:'TENCENT'}));
   expect(screen.queryByLabelText('腾讯算路调用上限')).toBeNull();
   expect(screen.getByRole('button',{name:'开始规划'}).hasAttribute('disabled')).toBe(false);
 } finally {
   view.unmount();
   vi.unstubAllGlobals();
 }
});

it('未核验货车草稿切换厂商后仍显示历史算路来源',async()=>{
 const initial=mock.api.getMockImplementation()!;
 const route={vehicle_id:'V',plate:'测试',task_ids:['A'],meters:1000,pieces:10,fee:'70.00',road_verified:false,
  stops:[],errors:[],segments:[{source:'LIVE',verified:false,meters:1000,seconds:100,polyline:[],crs:'GCJ02'}]};
 const shown={...plan,road_source:'UNVERIFIED',result:{...result,road_source:'UNVERIFIED',common:[],routes:[route],
  algorithm:{mode:'MANUAL',stop_reason:'',road_provider:'BAIDU'}}};
 mock.api.mockImplementation(async(path:string,method='GET',body?:unknown)=>{
  if(path==='/planning/capabilities')return {...cap,road_provider:'TENCENT',route_mode:'TRUCK'};
  if(path.includes('/plans?'))return {items:[shown],total:1,head_version:1};
  if(path==='/planning/plans/P')return shown;
  return initial(path,method,body);
 });
 render(<PlanPanel day={day} demand={demand} notify={()=>{}}/>);
 expect(await screen.findByText(/道路来源 百度地图/)).toBeTruthy();
 expect(screen.getByLabelText('腾讯算路调用上限')).toBeTruthy();
});
