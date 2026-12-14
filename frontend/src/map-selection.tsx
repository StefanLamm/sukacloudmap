import React,{useRef,useState} from 'react';
import {BoxSelect} from 'lucide-react';

type Pixel={x:number;y:number};
type Props={
  canvas:React.RefObject<HTMLDivElement|null>;
  project:()=>Array<Pixel&{id:string}>;
  onSelect:(ids:string[])=>void;
};
function rect(a:Pixel,b:Pixel){
  return {left:Math.min(a.x,b.x),top:Math.min(a.y,b.y),width:Math.abs(a.x-b.x),height:Math.abs(a.y-b.y)};
}
export function MapSelection({onSelect,canvas,project}:Props){
  const [selecting,setSelecting]=useState(false);
  const [box,setBox]=useState<ReturnType<typeof rect>>();
  const [message,setMessage]=useState('');
  const origin=useRef<(Pixel&{pointerId:number})|null>(null);
  function position(event:React.PointerEvent<HTMLDivElement>){
    const bounds=event.currentTarget.getBoundingClientRect();
    return {x:event.clientX-bounds.left,y:event.clientY-bounds.top};
  }
  function reset(){
    setBox(undefined);origin.current=null;setSelecting(false);
  }
  function end(event:React.PointerEvent<HTMLDivElement>){
    if(!canvas.current||origin.current?.pointerId!==event.pointerId)return;
    const area=rect(origin.current,position(event));
    const map=canvas.current.getBoundingClientRect(),layer=event.currentTarget.getBoundingClientRect();
    reset();
    try{
      const hits=project().filter(point=>{
        if(!Number.isFinite(point.x)||!Number.isFinite(point.y))throw Error();
        const x=point.x+map.left-layer.left-area.left,y=point.y+map.top-layer.top-area.top;
        return x>=0&&x<=area.width&&y>=0&&y<=area.height;
      });
      onSelect(hits.map(p=>p.id));
      setMessage('框内 '+hits.length+' 家门店');
    }catch{setMessage('暂时无法框选，请点击门店标记选择');}
  }
  return <>
    {selecting&&<div className="schedule-box" aria-label="拖动框选门店"
      onPointerDown={e=>{
        if(origin.current||e.button!==0)return;
        e.currentTarget.setPointerCapture(e.pointerId);
        origin.current={pointerId:e.pointerId,...position(e)};
      }}
      onPointerMove={e=>{if(origin.current?.pointerId===e.pointerId)setBox(rect(origin.current,position(e)));}}
      onPointerUp={end} onPointerCancel={reset}>
      {box&&<i style={box}/>}
    </div>}
    <div className="schedule-box-tools">
      <button type="button" className="button secondary" aria-pressed={selecting}
        onClick={()=>{reset();setMessage('');setSelecting(!selecting);}}><BoxSelect size={15}/>{selecting?'取消框选':'框选门店'}</button>
      {message&&<small role="status">{message}</small>}
    </div>
  </>;
}
