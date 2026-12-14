import React from 'react';
import {History,RefreshCw,Save} from 'lucide-react';
import {type PageSize,Pagination} from './pagination';
import {planOrigin} from './schedule-types';
import type {PlanMeta} from './plan-types';

type Props={
  versions: PlanMeta[];versionTotal:number;selected:PlanMeta|null;head:number;
  offset:number;historySize:PageSize;disabled:boolean;refresh:()=>void;
  open:(id:string)=>void;changePage:(offset:number,size:PageSize)=>void;restore:()=>void;
};
const shortTime=(s:string)=>s?.replace('T',' ').replace('+08:00','')??'—';
export function PlanHistory({versions,versionTotal,selected,head,offset,historySize,disabled,refresh,open,changePage,restore}:Props){
  return <section className="panel"><div className="panel-toolbar"><div className="panel-title"><History size={16}/><h2>历史版本</h2></div><button className="icon-button" aria-label="刷新方案历史" onClick={refresh}><RefreshCw size={14}/></button></div>
    {versions.map(v=><button className={'plan-version '+(selected?.id===v.id?'selected':'')} key={v.id} disabled={disabled} onClick={()=>open(v.id)}><span><b>V{v.version} · {v.status==='CONFIRMED'?'已确认':'草稿'}</b><strong>{v.unassigned_count||v.blocking_issue_count?'已核算小计 ':''}¥{v.total_fee}</strong></span><small>{shortTime(v.created_at)}</small><small>{planOrigin(v)}</small><small>{v.created_by} · {v.valid?'校验通过':v.blocking_issue_count===0?'分配校验通过，路线待核验':'有冲突'}{v.input_changed?' · 输入已变更':''}</small></button>)}{!versions.length&&<p className="plan-side-empty">尚未保存方案</p>}<Pagination label="方案历史" total={versionTotal} page={Math.floor(offset/historySize)} pageSize={historySize} disabled={disabled} onPageChange={n=>changePage(n*historySize,historySize)}
      onPageSizeChange={size=>changePage(0,size)}/>{selected&&selected.version!==head&&<button className="button secondary plan-restore" disabled={disabled} onClick={restore}><Save size={14}/> 从此版本恢复新草稿</button>}</section>;
}
