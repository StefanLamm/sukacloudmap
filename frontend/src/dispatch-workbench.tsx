import React, {useEffect, useMemo, useRef, useState} from 'react';
import {ArrowDown,ArrowUp,ChevronDown,GripVertical,LockKeyhole,LockKeyholeOpen,Search,Store,Truck} from 'lucide-react';
import {deliveryModeLabel,deliveryModeOptions} from './delivery-mode';
import {Pagination, PageSize, pageIndex} from './pagination';
import {Modal,ErrorMessage} from './ui';
import type {Insertion, Locks, WorkbenchProps} from './schedule-types';
import {arrangements,assignment,available,clock,deadline,dispatchModel,isVehicle,pieces,rate,reorder,slack,transfer,warehouseOf} from './dispatch-model';
import type {DispatchModel,Issue,Line,Shop} from './dispatch-model';
import './dispatch-workbench.css';

type Context = WorkbenchProps & {
  model:DispatchModel;
  assign:(stores:Shop[],to:string,position?:number)=>void;
  move:(line:Line,from:number,to:number)=>void;
  toggle:(kind:keyof Locks,id:string,caption:string)=>void;
};

const lockKinds={vehicle:'车辆',order:'相对顺序',routes:'整线',mode:'配送方式'};
const issueList:Issue[]=['超时','超载','缺少报价','仓库不符','报价不兼容','配送限制','车辆不可用','道路异常','待分配'];
const allFilters={q:'',province:'',city:'',district:'',warehouse:'',arrangement:'',delivery:'',min:'',max:'',sort:'',issue:''};
type Filters=typeof allFilters;

function match(t:Shop,f:Filters,model:DispatchModel){
  const issues=model.issues.get(t.id);
  return (!f.q||[t.code,t.name].some(v=>v.toLowerCase().includes(f.q.trim().toLowerCase())))&&
    (!f.province||f.province===t.province)&&(!f.city||f.city===t.city)&&(!f.district||f.district===t.district)&&
    (!f.warehouse||f.warehouse===t.warehouse_id)&&(!f.arrangement||f.arrangement===model.mode(t))&&
    (!f.delivery||f.delivery===(t.delivery_mode??'AUTO'))&&(!f.min||t.pieces>=Number(f.min))&&
    (!f.max||t.pieces<=Number(f.max))&&(!f.issue||(f.issue==='any'?!!issues&&!issues.has('待分配'):issues?.has(f.issue as Issue)));
}
function filterShops(stores:Shop[],f:Filters,model:DispatchModel) {
  const filtered=stores.filter(t=>match(t,f,model));
  if(f.sort)filtered.sort((a,b)=>f.sort==='asc'?a.pieces-b.pieces:b.pieces-a.pieces);
  return filtered;
}
function FiltersBar({f,change,model,stores}:{f:Filters;change:(f:Filters)=>void;model:DispatchModel;stores:Shop[]}){
  const props=(key:keyof Filters)=>({
    value:f[key],
    onChange:(e:React.ChangeEvent<HTMLInputElement|HTMLSelectElement>)=>change({...f,
      ...(key==='province'?{city:'',district:''}:key==='city'?{district:''}:{}),[key]:e.target.value})
  });
  const provinces=stores.filter(t=>!f.province||t.province===f.province);
  const cities=provinces.filter(t=>!f.city||t.city===f.city);
  const region=(rows:Shop[],key:'province'|'city'|'district',label:string)=>
    <select aria-label={'筛选'+label} {...props(key)}><option value="">全部{label}</option>
      {[...new Set(rows.map(t=>t[key]).filter(Boolean))].sort().map(v=><option key={v}>{v}</option>)}
    </select>;
  const more=[f.delivery,f.warehouse,f.issue,f.min,f.max,f.sort].filter(Boolean).length;
  return <div className="dw-filters">
    <div className="dw-flex">
      <label className="dw-find"><Search size={14}/><input aria-label="搜索调整门店" type="search" placeholder="门店编号或名称" {...props('q')}/></label>
      <button type="button" className="dw-link" disabled={!Object.values(f).some(Boolean)} onClick={()=>change(allFilters)}>清空筛选</button>
    </div>
    <div className="dw-selectors">
      {region(stores,'province','省份')}{region(provinces,'city','城市')}{region(cities,'district','区县')}
      <select aria-label="筛选配送安排" {...props('arrangement')}>
        <option value="">全部安排</option>
        {Object.entries(arrangements).map(([id,name])=><option key={id} value={id}>{name}</option>)}
        <optgroup label="已有专线">{[...model.lines].filter(([,l])=>l.stores.length||l.car.id===f.arrangement).map(([k])=><option key={k} value={k}>{model.name(k)}</option>)}</optgroup>
      </select>
    </div>
    <details>
      <summary>更多筛选{more?' · '+more+' 项已启用':''}<ChevronDown size={13}/></summary>
      <div className="dw-selectors">
        <select aria-label="筛选出货仓" {...props('warehouse')}>
          <option value="">全部出货仓</option>
          {[...new Set(stores.map(t=>t.warehouse_id))].map(id=><option key={id} value={id}>{model.warehouse(id)}</option>)}
        </select>
        <select aria-label="筛选配送限制" {...props('delivery')}>
          <option value="">配送限制</option>{deliveryModeOptions.map(([id,name])=><option key={id} value={id}>{name}</option>)}
        </select>
        <select aria-label="筛选异常状态" {...props('issue')}>
          <option value="">异常状态</option><option value="any">全部冲突</option>{issueList.map(k=><option key={k}>{k}</option>)}
        </select>
        <select aria-label="件数排序" {...props('sort')}>
          <option value="">默认排序</option><option value="desc">件数从多到少</option><option value="asc">件数从少到多</option>
        </select>
        <input type="number" min={0} aria-label="最少件数" placeholder="最少件数" {...props('min')}/>
        <input type="number" min={0} aria-label="最多件数" placeholder="最多件数" {...props('max')}/>
      </div>
    </details>
  </div>;
}

function LocksFor({ctx,t}:{ctx:Context;t:Shop}){
  const m=ctx.model.mode(t);
  if(m==='unassigned')return null;
  const kinds:(keyof Locks)[]=isVehicle(m)?['vehicle','order','mode']:['mode'];
  return <div className="dw-locks">{kinds.map(k=>{
    const held=ctx.locks[k].includes(t.id);
    const name=(held?'解锁':'锁定')+lockKinds[k];
    return <button type="button" key={k} aria-label={name+' '+t.code} aria-pressed={held} disabled={ctx.busy}
      title={k==='order'?'锁定车辆，并保持本线所有顺序锁定门店之间的先后关系':k==='vehicle'?'固定车辆，允许调整站序':'保持专车或共配方式'}
      onClick={()=>ctx.toggle(k,t.id,t.name)}>{held?<LockKeyhole size={12}/>:<LockKeyholeOpen size={12}/>}{lockKinds[k]}</button>;
  })}</div>;
}

function Shift({ctx,line,shop}:{ctx:Context;line?:Line;shop:Shop}){
  const at=line?.order.get(shop.id)??0;
  return <div className="dw-order">
    {[-1,1].map(step=><button type="button" className="icon-button" key={step} aria-label={(step<0?'上移 ':'下移 ')+shop.code}
      disabled={ctx.busy||!line||!reorder(line,at,at+step,ctx.locks)} onClick={()=>line&&ctx.move(line,at,at+step)}>
      {step<0?<ArrowUp size={14}/>:<ArrowDown size={14}/>}
    </button>)}
  </div>;
}

function ArrangeSelect({ctx,t,leave=false}:{ctx:Context;t:Shop;leave?:boolean}){
  const {model,busy,locks}=ctx;
  const m=model.mode(t);
  const ids=[...Object.keys(arrangements),...model.lines.keys()];
  return <select aria-label={(leave?'移出专线 ':'配送安排 ')+t.code} disabled={busy||locks.routes.includes(m)||locks.order.includes(t.id)||locks.vehicle.includes(t.id)}
    value={leave?'':m} onChange={e=>ctx.assign([t],e.target.value)}>
    {leave&&<option value="" disabled>移出至…</option>}
    {ids.filter(id=>!leave||id!==m).map(id=>{
      // Check the current option too, including an existing invalid assignment.
      const reason=assignment(model,locks,[t],id).reason;
      const invalid=(id==='common'&&t.delivery_mode==='DEDICATED_ONLY')||(id!=='common'&&id!=='unassigned'&&t.delivery_mode==='COMMON_ONLY');
      const line=model.lines.get(id);
      return <option key={id} value={id} disabled={!!reason||invalid}>
        {model.name(id)}{reason?' · '+reason:line?' · 余 '+(line.car.max_pieces-line.load)+' 件':''}
      </option>;
    })}
  </select>;
}

function Capacity({ctx,line,chosen}:{ctx:Context;line:Line;chosen:Shop[]}){
  const {model,locks}=ctx;
  const {car,load,stores,tight,pending,last,receipt}=line;
  const cap=car.max_pieces;
  const {after,incoming,reason}=assignment(model,locks,chosen,car.id);
  const show=chosen.length>0;
  const pendingInfo=pending?'时刻、费用、轨迹待试算':!stores.length?'空闲 · 尚未排线':'末站卸完 '+clock(last,ctx.input.delivery_date);
  return <div className="dw-capacity">
    <div className="dw-flex">
      <b className={load>cap?'dw-warn':''}>{load} / {cap} 件 · {rate(load,cap)}</b>
      <span>{load>cap?'超载 '+(load-cap):'剩余 '+(cap-load)} 件</span>
    </div>
    <div className="dw-track" aria-hidden="true">
      <span style={{width:Math.min(100,load*100/cap)+'%'}}/>
      <i className={after>cap?'over':''} style={{width:Math.max(0,Math.min(cap-load,after-load)*100/cap)+'%'}}/>
    </div>
    <div className="dw-flex dw-muted">
      <span>{pendingInfo}</span>
      {!!receipt && <span>{(receipt.meters/1000).toFixed(1)} km · {receipt.fee==null?'待核价':'¥'+receipt.fee}</span>}
    </div>
    {tight&&<span className={tight.minutes<0?'dw-warn':'dw-muted'}>最紧张 · {tight.shop.name} {tight.minutes<0?'晚 '+(-tight.minutes):'余 '+tight.minutes} 分钟</span>}
    {show&&<div className="dw-flex dw-project">
      <div>{incoming.length>0&&<div>调入后 {after} 件 · {rate(after,cap)} · {after>cap?'超 '+(after-cap):'余 '+(cap-after)} 件</div>}
        {reason&&<span className="dw-warn">{reason}</span>}{!incoming.length&&'所选门店已在线内'}
      </div>
      <button className="button secondary" type="button" aria-label={'调入 '+model.name(car.id)} disabled={ctx.busy||!!reason||!incoming.length}
        onClick={()=>ctx.assign(chosen,car.id)}>调入此线</button>
    </div>}
  </div>;
}

function Fleet({ctx,chosen,focus,byLine}:{ctx:Context;chosen:Shop[];focus:(id:string)=>void;byLine:boolean}){
  const {model,vehicleId}=ctx;
  const [query,setQuery]=useState('');
  const rows=[...model.lines.values()].filter(({car})=>model.name(car.id).toLowerCase().includes(query.trim().toLowerCase()));
  return <section className="dw-panel dw-fleet" aria-label="当日车辆">
    <div className="dw-head"><h3>全部车辆 <small>{model.lines.size}</small></h3><span className="dw-muted">{byLine?'选择专线':'按件数计算装载率'}</span></div>
    <input className="dw-car-search" type="search" placeholder="搜索车牌" aria-label="搜索调度车辆" value={query} onChange={e=>setQuery(e.target.value)}/>
    <div className="dw-list">
      {rows.map(line=>{
        const {car,stores,load}=line;
        return <div className={'dw-car'+(vehicleId===car.id?' current':'')} key={car.id}>
          <button type="button" className="dw-car-title" aria-label={'查看专线 '+model.name(car.id)} aria-pressed={byLine&&vehicleId===car.id}
            onClick={()=>focus(car.id)}>
            <b>{model.name(car.id)}</b>
            <span>{ctx.locks.routes.includes(car.id)&&<LockKeyhole size={12}/>} {available(car)?stores.length?stores.length+' 店':'空闲':'不可用'}</span>
          </button>
          <div className="dw-muted">{model.warehouse(warehouseOf(car))}</div>
          {byLine?<div className={load>car.max_pieces?'dw-warn':'dw-mini-load'}>{load}/{car.max_pieces} 件 · {rate(load,car.max_pieces)}</div>
            :<Capacity ctx={ctx} line={line} chosen={chosen}/>}
        </div>;
      })}
      {!rows.length&&<p className="dw-empty">没有匹配车辆</p>}
    </div>
  </section>;
}

function StopPosition({ctx,t,line,at}:{ctx:Context;t:Shop;line:Line;at:number}){
  const [value,setValue]=useState<string>();
  function submit(n:string){
    setValue(undefined);
    if(n!==String(at))ctx.move(line,at,Number(n));
  }
  return <input type="number" min={1} max={line.stores.length} className="dw-seq" aria-label={'目标序号 '+t.code}
    value={value??String(at)} disabled={ctx.busy||ctx.locks.routes.includes(line.car.id)}
    onChange={e=>setValue(e.target.value)}
    onBlur={e=>submit(e.target.value)}
    onKeyDown={e=>{if(e.key==='Enter'){e.preventDefault();e.currentTarget.blur();}if(e.key==='Escape')setValue(undefined);}}/>;
}

function Itinerary({ctx,line,position,setPosition}:{ctx:Context;line:Line;position:number;setPosition:(n:number)=>void}){
  const {car,stores,stops}=line;
  const {model,locks,input,busy}=ctx;
  const held=locks.routes.includes(car.id);
  const [hover,setHover]=useState<string>();
  const dragging=useRef<{id:string;line:Line}|undefined>(undefined);
  const day=input.delivery_date;
  return <section className="dw-panel dw-itinerary" aria-label="专线配送顺序">
    <div className="dw-head">
      <h3>{model.name(car.id)} · {stores.length} 站</h3>
      <button type="button" aria-pressed={held} className="dw-btn" disabled={busy||!stores.length}
        onClick={()=>ctx.toggle('routes',car.id,model.name(car.id))}>{held?<LockKeyhole size={13}/>:<LockKeyholeOpen size={13}/>}{held?'解锁整线':'锁定整线'}</button>
    </div>
    <Capacity ctx={ctx} line={line} chosen={[]}/>
    {!!stores.length&&<label className="dw-insert">新门店插入位置
      <select aria-label="新门店插入位置" value={position} disabled={busy||held} onChange={e=>setPosition(Number(e.target.value))}>
        <option value={stores.length+1}>线路末尾</option>
        {stores.map((t,i)=><option key={t.id} value={i+1}>{i+1} · {t.name} 前{i?'（'+stores[i-1].name+' 后）':''}</option>)}
      </select>
    </label>}
    <div className="dw-list">
      {stores.map((t,i)=>{
        const stop=stops.get(t.id);
        const limit=deadline(t);
        const margin=slack(t,stop);
        const late=margin&&margin.minutes<0;
        const at=i+1;
        return <article key={t.id} className={'dw-stop'+(hover===t.id?' drop':'')}
          draggable={!busy&&!held}
          onDragStart={e=>{
            dragging.current={id:t.id,line};e.dataTransfer.setData('text/plain',t.code);e.dataTransfer.effectAllowed='move';
          }}
          onDragEnd={()=>{dragging.current=undefined;setHover(undefined);}}
          onDragOver={e=>{if(dragging.current){e.preventDefault();setHover(t.id);}}}
          onDrop={e=>{
            e.preventDefault();const source=dragging.current;
            if(source?.line===line)ctx.move(line,line.order.get(source.id)!,at);
            dragging.current=undefined;setHover(undefined);
          }}>
          <div className="dw-flex">
            <div className="dw-stop-name"><GripVertical size={15}/><StopPosition ctx={ctx} t={t} line={line} at={at}/><b>{t.name}</b></div>
            <span>{t.pieces} 件</span>
          </div>
          <div className="dw-flex dw-times">
            <span className={late?'dw-warn':''}>到店 {line.pending?'待试算':clock(stop?.arrival_at,day)}</span>
            <span>卸完 {line.pending?'待试算':clock(stop?.departure_at,day)}</span>
            <span>最晚 {clock(limit,day)}</span>
          </div>
          {late&&<span className="dw-warn">{margin.limit}超时 {-margin.minutes} 分钟</span>}
          <div className="dw-stop-actions"><Shift ctx={ctx} line={line} shop={t}/><ArrangeSelect ctx={ctx} t={t} leave/></div>
          <LocksFor ctx={ctx} t={t}/>
        </article>;
      })}
      {!stores.length&&<p className="dw-empty">空闲车辆 · 可从候选门店加入</p>}
    </div>
  </section>;
}

type SearchView = {filters:Filters;page:number;size:PageSize};
const initialView:SearchView={filters:allFilters,page:0,size:10};

function Candidate({ctx,t,line,position,suggest}:{ctx:Context;t:Shop;line:Line;position:number;suggest:(t:Shop)=>void}){
  const {model,locks,busy}=ctx;
  const {car}=line;
  const {after,reason}=assignment(model,locks,[t],car.id);
  const left=car.max_pieces-after;
  return <>
    <div className="dw-flex dw-candidate">
      <span>加入后 {after} 件 · {rate(after,car.max_pieces)} · {left<0?'超 '+(-left):'余 '+left} 件</span>
      <div className="dw-inline">
        {ctx.recommend&&<button type="button" className="dw-link" aria-label={'推荐位置 '+t.code}
          disabled={busy||!!reason} onClick={()=>suggest(t)}>推荐位置</button>}
        <button type="button" className="dw-btn" aria-label={'加入专线 '+t.code} disabled={busy||!!reason}
          onClick={()=>ctx.assign([t],car.id,position)}>{isVehicle(model.mode(t))?'转入':'加入'}</button>
      </div>
    </div>
    {reason&&<div className="dw-warn">{reason}</div>}
  </>;
}

function Stores({ctx,line,view,update,chosen,position,suggest}:{
  ctx:Context;line?:Line;view:SearchView;update:(v:SearchView)=>void;chosen:Shop[];position:number;suggest:(t:Shop)=>void;
}){
  const {model,locks,tasks,selected,onSelect,busy}=ctx;
  const {filters,page,size}=view;
  const list=useRef<HTMLDivElement>(null);
  const candidates=line?tasks.filter(t=>!line.order.has(t.id)):tasks;
  const rows=filterShops(candidates,filters,model);
  const visible=new Set(rows.map(t=>t.id));
  const current=pageIndex(page,rows.length,size);
  const shown=rows.slice(current*size,(current+1)*size);
  const selectedSet=new Set(selected);
  const hidden=chosen.filter(t=>!visible.has(t.id));
  const selectedPage=shown.every(t=>selectedSet.has(t.id));
  function select(stores:Shop[],add:boolean) {
    const ids=new Set(selected);
    stores.forEach(t=>add?ids.add(t.id):ids.delete(t.id));
    onSelect([...ids]);
  }
  function setView(patch:Partial<SearchView>){
    update({...view,page:0,...patch});
    if(list.current)list.current.scrollTop=0;
  }
  return <section className="dw-panel dw-stores" aria-label={line?'候选门店':'全部门店'}>
    <div className="dw-head">
      <h3>{line?'候选门店':'按门店调整'} <small>{rows.length} 店 · {pieces(rows)} 件</small></h3>
      <button type="button" className="dw-link" disabled={busy||shown.length===0} onClick={()=>select(shown,!selectedPage)}>
        {shown.length>0&&selectedPage?'取消本页选择':'选中本页'}
      </button>
    </div>
    <FiltersBar f={filters} change={filters=>setView({filters})} model={model} stores={tasks}/>
    {!!chosen.length&&<div className="dw-bulk">
      <div className="dw-flex">
        <strong role="status">已选 {chosen.length} 店 · {pieces(chosen)} 件{hidden.length>0?'（筛选外 '+hidden.length+' 店）':''}</strong>
        <button type="button" className="dw-link" onClick={()=>onSelect([])}>清空已选</button>
      </div>
      {hidden.length>0&&<div className="dw-flex dw-warn">
        <span>批量操作包括筛选外的门店</span>
        <button type="button" className="dw-link" onClick={()=>select(hidden,false)}>仅保留筛选内</button>
      </div>}
      <div className="dw-inline">
        {(line?[line.car.id]:Object.keys(arrangements)).map(to=>{
          const {incoming,reason,after}=assignment(model,locks,chosen,to);
          return <div key={to} className="dw-batch-item">
            <button type="button" className="dw-btn" disabled={busy||!!reason||!incoming.length}
              onClick={()=>ctx.assign(chosen,to,line?position:undefined)}>
              {line?'批量调入 '+model.name(to)+' · '+incoming.length+' 店':'转'+model.name(to)}
            </button>
            {line&&incoming.length>0&&<span>调入后 {after} 件 · {rate(after,line.car.max_pieces)} · {line.car.max_pieces>=after?'余 '+(line.car.max_pieces-after):'超 '+(after-line.car.max_pieces)} 件</span>}
            {reason&&<div className="dw-warn">{reason}</div>}
          </div>;
        })}
      </div>
    </div>}
    <div className="dw-list" ref={list}>
      {shown.map(t=>{
        const m=model.mode(t);
        const source=model.lines.get(m);
        const issues=model.issues.get(t.id);
        const margin=slack(t,source?.stops.get(t.id));
        const checked=selectedSet.has(t.id);
        return <article className={'dw-store'+(checked?' selected':'')} key={t.id}>
          <label className="dw-flex dw-store-label">
            <input type="checkbox" aria-label={'选择门店 '+t.code} checked={checked} disabled={busy}
              onChange={e=>select([t],e.target.checked)}/>
            <span><b>{t.name}</b> <small>{t.code}</small></span>
            <strong>{t.pieces} 件</strong>
          </label>
          <div className="dw-store-info">
            <span>{[t.province,t.city,t.district].filter(Boolean).join(' ')}</span>
            <span>{model.warehouse(t.warehouse_id)}</span>
            <span>{deliveryModeLabel(t.delivery_mode)}</span>
            {(line||source)&&<b>{model.name(m)}{source?' · 第 '+source.order.get(t.id)+' 站':''}</b>}
            {issues&&<span className="dw-warn">{[...issues].map(issue=>
              issue==='超时'&&margin&&margin.minutes<0?margin.limit+'超时 '+(-margin.minutes)+' 分钟':issue).join(' · ')}</span>}
          </div>
          {line?<Candidate ctx={ctx} line={line} position={position} t={t} suggest={suggest}/>:<>
            <div className="dw-stop-actions"><ArrangeSelect ctx={ctx} t={t}/><Shift ctx={ctx} line={source} shop={t}/></div>
            <LocksFor ctx={ctx} t={t}/>
          </>}
        </article>;
      })}
      {!shown.length&&<div className="dw-empty">没有匹配的{line?'候选':''}门店</div>}
    </div>
    <Pagination label="人工调整" page={current} pageSize={size} total={rows.length} disabled={busy}
      onPageChange={page=>setView({page})} onPageSizeChange={size=>setView({size})}/>
  </section>;
}

type Suggestions={store:Shop;line:Line;locks:Locks;items?:Insertion[];error?:string};
function Positions({ctx,results,close}:{ctx:Context;results:Suggestions;close:()=>void}){
  const {store,line,items,error}=results;
  const options=[...(items??[])].sort((a,b)=>Number(b.feasible)-Number(a.feasible)||
    Number(a.delta_fee??Infinity)-Number(b.delta_fee??Infinity));
  return <Modal title="推荐插入位置" description={store.name+' · '+store.pieces+' 件 → '+ctx.model.name(line.car.id)} onClose={close}>
    {error?<ErrorMessage text={error}/>:!items?<p role="status">正在比较各站的里程、费用和时间风险…</p>
      :!items.length?<p>暂无可比较的位置</p>:options.map((item,i)=>{
        const {position,delta_fee,delta_meters,feasible,notice}=item;
        const next=line.stores[position-1];
        return <div className="dw-flex dw-suggestion" key={position}>
          <div>
            <b>{i===0&&feasible&&delta_fee!=null?'推荐 · ':''}第 {position} 站 · {next?next.name+' 前':'线路末尾'}</b>
            <div>增量里程 {delta_meters==null?'未知':(delta_meters/1000).toFixed(2)+' km'} · 增量费用 {delta_fee==null?'未知':'¥'+delta_fee}</div>
            <span className={feasible?'dw-muted':'dw-warn'}>{notice||(feasible?'符合限制':'不满足限制')}</span>
          </div>
          <button className="button secondary" type="button" aria-label={'采纳第 '+position+' 站'} disabled={!feasible||ctx.busy}
            onClick={()=>{ctx.assign([store],line.car.id,position);close();}}>采纳</button>
        </div>;
      })}
  </Modal>;
}

export function DispatchWorkbench(props:WorkbenchProps) {
  const {tasks,input,choices,locks,busy,result,preview,selected,onChange,onSelect,onVehicle,vehicleId,recommend}=props;
  const model=useMemo(()=>dispatchModel(input,tasks,choices,result,preview,props.providerChanged),
    [input,tasks,choices,result,preview,props.providerChanged]);
  const [byLine,setByLine]=useState(false);
  useEffect(()=>{
    if(props.focusLine&&props.focusLine>0){setByLine(true);setError('');}
  },[props.focusLine]);
  const [storeView,setStoreView]=useState(initialView);
  const [lineView,setLineView]=useState(initialView);
  const [error,setError]=useState('');
  const [insert,setInsert]=useState<{line:Line;position:number}>();
  const [suggestions,setSuggestions]=useState<Suggestions>();
  const line=model.lines.get(vehicleId)??[...model.lines.values()].find(l=>l.stores.length)??[...model.lines.values()][0];
  const position=insert&&insert.line===line?insert.position:(line?.stores.length??0)+1;
  const chosen=[...new Set(selected)].flatMap(id=>model.byId.get(id)??[]);
  const conflicts=[...model.issues.values()].filter(set=>!set.has('待分配')).length;
  const auto=tasks.filter(t=>model.mode(t)==='dedicated_auto');
  function switchView(mode:boolean,id?:string){
    setByLine(mode);
    if(mode&&line)onVehicle(id??line.car.id);
    setError('');
  }
  function change(next:WorkbenchProps['choices'],description:string,nextLocks?:Locks){
    setError('');
    setInsert(undefined);
    onChange(next,description,nextLocks);
  }
  const ctx:Context={
    ...props,model,vehicleId:byLine?line?.car.id:vehicleId,
    assign(stores,to,at){
      if(busy)return;
      const {reason,incoming}=assignment(model,locks,stores,to);
      if(reason)return setError(reason);
      if(!incoming.length)return;
      const description=(incoming.length===1?incoming[0].name:incoming.length+' 家门店')+' · '+pieces(incoming)+' 件 → '+model.name(to);
      change(transfer(choices,model,incoming,to,at),description);
      if(isVehicle(to)&&!byLine)onVehicle(to);
      if(stores===chosen)onSelect([]);
      else if(selected.some(id=>incoming.some(t=>t.id===id)))onSelect(selected.filter(id=>!incoming.some(t=>t.id===id)));
    },
    move(route,from,to){
      if(busy||from===to)return;
      const order=reorder(route,from,to,locks);
      if(!order)return setError(!Number.isInteger(to)||to<1||to>route.stores.length?'目标序号应为 1 至 '+route.stores.length+' 的整数':'无法改变已锁定的顺序，请先解锁。');
      const next={...choices};
      order.forEach((t,i)=>next[t.id]={mode:route.car.id,order:i+1});
      change(next,route.stores[from-1].name+' · 第 '+from+' 站 → 第 '+to+' 站');
    },
    toggle(kind,id,caption){
      if(busy)return;
      const held=locks[kind].includes(id);
      const next=held?locks[kind].filter(k=>k!==id):[...locks[kind],id];
      change(choices,caption+' · '+(held?'解锁':'锁定')+lockKinds[kind],{...locks,[kind]:next});
    }
  };
  async function suggest(store:Shop){
    if(!line||!recommend||busy)return;
    const request={store,line,locks};
    setSuggestions(request);
    function finish(response:Partial<Suggestions>){
      setSuggestions(active=>active===request?{...request,...response}:active);
    }
    try{finish({items:await recommend(store.id,line.car.id)});}
    catch(e){finish({error:e instanceof Error?e.message:'无法获取推荐位置，请检查地图服务。'});}
  }
  return <section className="dw" aria-label="人工调度工作台">
    <div className="dw-flex dw-top">
      <div className="dw-tabs" role="group" aria-label="调度视角">
        <button type="button" aria-pressed={!byLine} onClick={()=>switchView(false)}><Store size={15}/>按门店</button>
        <button type="button" aria-pressed={byLine} disabled={!line} onClick={()=>switchView(true)}><Truck size={16}/>按专线</button>
      </div>
      <div className="dw-inline">
        {!!auto.length&&<span>自动分车待核算 · {auto.length} 店 / {pieces(auto)} 件</span>}
        <button type="button" className={'dw-link'+(conflicts?' dw-warn':'')} disabled={!conflicts}
          onClick={()=>{switchView(false);setStoreView({...storeView,filters:{...allFilters,issue:'any'},page:0});}}>冲突 {conflicts} 店</button>
      </div>
    </div>
    <ErrorMessage text={error}/>
    <div className={'dw-grid'+(byLine?' dw-grid-line':'')}>
      {byLine&&line&&<Itinerary ctx={ctx} line={line} position={position} setPosition={position=>setInsert({line,position})}/>}
      <Stores ctx={ctx} line={byLine?line:undefined} view={byLine?lineView:storeView}
        update={byLine?setLineView:setStoreView} chosen={chosen} position={position} suggest={suggest}/>
      <Fleet ctx={ctx} byLine={byLine} chosen={chosen} focus={id=>switchView(true,id)}/>
    </div>
    {byLine&&suggestions&&suggestions.line===line&&suggestions.locks===locks&&
      <Positions ctx={ctx} results={suggestions} close={()=>setSuggestions(undefined)}/>}
  </section>;
}
