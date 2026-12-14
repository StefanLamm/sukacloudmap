import React,{useState} from 'react';
import {fireEvent,render,screen,within} from '@testing-library/react';
import {describe,expect,it,vi} from 'vitest';
import {DispatchWorkbench} from './dispatch-workbench';
import {assignment,conflictCount,dispatchModel,slack,type Shop} from './dispatch-model';
import {initialChoices,makeDraft} from './plan-draft';
import type {Input,Result,RouteRow} from './plan-types';
import {noLocks,type WorkbenchProps} from './schedule-types';

const tasks:Shop[]=Array.from({length:12},(_,n)=>({
  id:'s'+n,code:'D'+n,name:'门店'+n,pieces:n===2?7:5,warehouse_id:'W',
  province:n===0?'福建省':'浙江省',city:n===0?'厦门市':n===1?'绍兴市':'杭州市',
  district:n===0?'思明区':n===1?'越城区':'上城区',
  latest_arrival_at:'2026-12-04T23:50:00+08:00',common_unit_price:'1.00',dedicated_quote_version:{signature:'q1'}
}));
const input:Input={delivery_date:'2026-12-04',tasks,warehouses:[{id:'W',name:'主仓'}],
  vehicles:['A','B','C','D'].map(id=>({id,plate:'车'+id,warehouse_id:'W',available:true,day_available:id!=='D',max_pieces:id==='B'?16:100}))};
function route(id:string,ids:string[]):RouteRow {
  return {vehicle_id:id,task_ids:ids,fee:'102.00',meters:40000,segments:[],errors:[],pieces:ids.length*5,road_verified:false,
    stops:ids.map((task_id,i)=>({task_id,pieces:5,wait_seconds:0,arrival_at:'2026-12-04T23:'+(i?'55':'30')+':00+08:00',
      unload_start_at:'2026-12-04T23:'+(i?'55':'30')+':00+08:00',departure_at:i?'2026-12-05T00:12:00+08:00':'2026-12-04T23:41:00+08:00'}))};
}
const result:Result={routes:[route('A',['s0','s1']),route('B',['s11'])],unassigned:[],fees_complete:true,
  common:tasks.slice(2,11).map(t=>({task_id:t.id,pieces:t.pieces,fee:String(t.pieces),reason:'共配'})),
  total_fee:'251.00',confirmable:false,road_source:'FIXTURE',check:{valid:false,task_count:12,total_pieces:62,used_vehicles:2,
    dedicated_fee:'204.00',common_fee:'47.00',issues:[]},algorithm:{mode:'MANUAL',stop_reason:'TEST'}};
function Harness(props:Partial<WorkbenchProps>){
  const [choices,setChoices]=useState(()=>initialChoices(result));
  const [locks,setLocks]=useState(noLocks);
  const [selected,onSelect]=useState<string[]>([]);
  const [vehicleId,onVehicle]=useState('A');
  return <DispatchWorkbench {...{tasks,input,result,choices,locks,selected,onSelect,vehicleId,onVehicle}} busy={false}
    onChange={(next,_,held)=>{setChoices(next);if(held)setLocks(held);}} {...props}/>;
}
const click=(label:string)=>fireEvent.click(screen.getByLabelText(label));
const button=(name:string)=>screen.getByRole('button',{name}) as HTMLButtonElement;
const select=(label:string,value:string)=>fireEvent.change(screen.getByLabelText(label),{target:{value}});
const read=(label:string)=>(screen.getByLabelText(label) as HTMLSelectElement).value;

describe('双视角调度',()=>{
  it('跨页和联合筛选保留勾选，批量调入扣除目标车已有件数，两个视角立即共享结果',()=>{
    render(<Harness/>);
    expect(screen.getByText('末站卸完 次日 00:12')).toBeTruthy();
    expect(screen.getByText(/最紧张 · 门店1 晚 5 分钟/)).toBeTruthy();
    click('选择门店 D0');
    fireEvent.click(button('第 2 页'));
    click('选择门店 D11');
    select('筛选省份','浙江省');
    select('筛选城市','杭州市');
    select('筛选区县','上城区');
    select('筛选配送安排','B');
    expect(screen.getByText('已选 2 店 · 10 件（筛选外 1 店）')).toBeTruthy();
    expect(screen.getByText('调入后 10 件 · 62.5% · 余 6 件')).toBeTruthy();
    expect(button('调入 车D').disabled).toBe(true);
    click('调入 车B');
    expect(screen.getAllByText('时刻、费用、轨迹待试算')).toHaveLength(2);
    expect(screen.queryByText('末站卸完 次日 00:12')).toBeNull();
    fireEvent.click(button('按专线'));
    expect(read('目标序号 D11')).toBe('1');
    expect(read('目标序号 D0')).toBe('2');
    fireEvent.click(button('按门店'));
    expect(read('筛选城市')).toBe('杭州市');
    select('筛选省份','福建省');
    expect(read('筛选城市')).toBe('');
    expect(read('筛选区县')).toBe('');
    expect(read('配送安排 D0')).toBe('B');
  });

  it('超载操作禁用并说明超量，按下货量搜索候选门店不会过滤线路',()=>{
    render(<Harness/>);
    click('选择门店 D1');click('选择门店 D2');
    expect(button('调入 车B').disabled).toBe(true);
    expect(screen.getByText('还剩 11 件，调入 12 件，超出 1 件')).toBeTruthy();
    fireEvent.click(button('清空已选'));
    click('查看专线 车A');
    select('最少件数','6');
    expect(screen.queryByLabelText('选择门店 D3')).toBeNull();
    expect(screen.getByText('加入后 17 件 · 17% · 余 83 件')).toBeTruthy();
    expect(screen.getByText('到店超时 5 分钟')).toBeTruthy();
    select('新门店插入位置','2');
    click('加入专线 D2');
    expect(read('目标序号 D0')).toBe('1');
    expect(read('目标序号 D2')).toBe('2');
    expect(read('目标序号 D1')).toBe('3');
    select('移出专线 D2','unassigned');
    fireEvent.click(button('按门店'));
    expect(read('配送安排 D2')).toBe('unassigned');
  });

  it('支持序号、拖放、上下移与相对顺序锁、车辆锁及整线锁',()=>{
    render(<Harness/>);click('查看专线 车A');
    select('目标序号 D1','1');fireEvent.blur(screen.getByLabelText('目标序号 D1'));
    expect(read('目标序号 D1')).toBe('1');
    const drag=screen.getByLabelText('目标序号 D1').closest('article')!;
    const drop=screen.getByLabelText('目标序号 D0').closest('article')!;
    fireEvent.dragStart(drag,{dataTransfer:{setData:vi.fn()}});
    fireEvent.dragOver(drop);fireEvent.drop(drop);
    expect(read('目标序号 D1')).toBe('2');
    click('锁定车辆 D1');
    expect((screen.getByLabelText('移出专线 D1') as HTMLSelectElement).disabled).toBe(true);
    click('上移 D1');expect(read('目标序号 D1')).toBe('1');
    click('锁定相对顺序 D1');click('锁定相对顺序 D0');
    expect(button('下移 D1').disabled).toBe(true);
    fireEvent.click(button('锁定整线'));
    expect(button('加入专线 D2').disabled).toBe(true);
    fireEvent.click(button('解锁整线'));
    expect(button('加入专线 D2').disabled).toBe(false);
  });

  it('推荐插入优先可行且低价的位置，拒绝超时方案，采纳后重排站序',async()=>{
    const recommend=vi.fn(async()=>[
      {position:3,delta_meters:100,delta_fee:'-12.00',feasible:false,notice:'超时 3 分钟'},
      {position:1,delta_meters:1100,delta_fee:'2.00',feasible:true,notice:'余 4 分钟'},
      {position:2,delta_meters:500,delta_fee:'1.00',feasible:true,notice:'余 10 分钟'}
    ]);
    render(<Harness recommend={recommend}/>);
    click('查看专线 车A');click('推荐位置 D2');
    expect(recommend).toHaveBeenCalledWith('s2','A');
    const dialog=within(await screen.findByRole('dialog'));
    expect(await dialog.findByText('推荐 · 第 2 站 · 门店1 前')).toBeTruthy();
    expect(button('采纳第 3 站').disabled).toBe(true);
    click('采纳第 2 站');
    expect(read('目标序号 D2')).toBe('2');
    expect(screen.queryByRole('dialog')).toBeNull();
  });
});

it('覆盖自动待分车、异仓、报价不兼容、车型限制、配送方式锁和跨营业时间',()=>{
  const choices=initialChoices(result);
  choices.s1={mode:'dedicated_auto',order:1};
  const model=dispatchModel(input,tasks,choices,result);
  expect(model.lines.get('A')!.load).toBe(5);
  expect(assignment(model,noLocks(),[tasks[0],tasks[1]],'A').after).toBe(10);
  expect(assignment(model,noLocks(),[{...tasks[2],warehouse_id:'W2'}],'A').reason).toContain('出货仓不同');
  expect(assignment(model,noLocks(),[{...tasks[2],dedicated_quote_version:{signature:'x'}}],'A').reason).toBe('专车报价不兼容');
  expect(assignment(model,noLocks(),[{...tasks[2],delivery_mode:'COMMON_ONLY'}],'A').reason).toContain('仅允许共配');
  expect(assignment(model,{...noLocks(),mode:['s2']},[tasks[2]],'A').reason).toContain('配送方式已锁定');
  expect(makeDraft(tasks,choices).auto_dedicated_ids).toEqual(['s1']);
  expect(conflictCount(tasks,input,choices,result)).toBe(0);
  expect(conflictCount(tasks,input,initialChoices(result),result)).toBe(1);
  expect(slack({...tasks[0],business_close_at:'2026-12-04T23:26:00+08:00'},result.routes[0].stops[0])).toEqual({minutes:-4,limit:'开始卸货'});
});

it('切换地图厂商使原车时刻失效，地图选线保留勾选和筛选，试算后恢复对应车时刻',()=>{
  const test=render(<Harness providerChanged/>);
  expect(screen.queryByText('末站卸完 次日 00:12')).toBeNull();
  expect(screen.getAllByText('时刻、费用、轨迹待试算')).toHaveLength(2);
  select('搜索调整门店','D2');click('选择门店 D2');
  test.rerender(<Harness providerChanged focusLine={1} vehicleId="B"/>);
  expect(read('目标序号 D11')).toBe('1');
  expect((screen.getByLabelText('选择门店 D2') as HTMLInputElement).checked).toBe(true);
  test.rerender(<Harness providerChanged focusLine={2} vehicleId="A" preview={result}/>);
  expect(screen.getByText('末站卸完 次日 00:12')).toBeTruthy();
  fireEvent.click(button('按门店'));
  expect(read('搜索调整门店')).toBe('D2');
});

it('整线转入同步移出来源线，转共配后还原候选，配送方式锁可解除',()=>{
  render(<Harness/>);
  click('锁定配送方式 D2');
  click('查看专线 车A');
  expect(button('加入专线 D2').disabled).toBe(true);
  select('搜索调整门店','D11');
  click('加入专线 D11');
  expect(read('目标序号 D11')).toBe('3');
  click('查看专线 车B');
  expect(screen.queryByLabelText('目标序号 D11')).toBeNull();
  click('查看专线 车A');
  select('移出专线 D11','common');
  expect(screen.getByLabelText('加入专线 D11')).toBeTruthy();
  fireEvent.click(button('按门店'));click('解锁配送方式 D2');
  fireEvent.click(button('按专线'));select('搜索调整门店','D2');
  expect(button('加入专线 D2').disabled).toBe(false);
});
