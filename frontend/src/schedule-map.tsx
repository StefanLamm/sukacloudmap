import React,{useState} from 'react';
import {LocationMap,type MapPoint,type MapLine} from './location-map';
import {roadSegments,routeColors} from './plan-map';
import type {WorkbenchProps} from './schedule-types';

type Props=Pick<WorkbenchProps,'input'|'tasks'|'choices'|'result'|'preview'|'selected'|'onSelect'|'vehicleId'|'onVehicle'|'providerChanged'>
  &{changed:Set<string>};
export function ScheduleMap({input,tasks,choices,result,preview,changed,providerChanged,selected,onSelect,vehicleId,onVehicle}:Props){
  const [old,setOld]=useState(true);
  const [current,setCurrent]=useState(true);
  const cars=new Map(input.vehicles.map((v,i)=>[v.id,{...v,color:routeColors[i%routeColors.length]}]));
  const active=new Set(selected);
  const points:MapPoint[]=tasks.map(task=>{
    const mode=choices[task.id]?.mode;
    const car=cars.get(mode);
    const picked=active.has(task.id);
    const mark=car?String(choices[task.id].order):'·';
    return {id:task.id,longitude:task.longitude,latitude:task.latitude,crs:task.crs,
      name:task.name+' · '+task.pieces+' 件'+(car?' · '+(car.plate??car.id):''),
      markerLabel:picked?'✓':mark,color:picked?'#082f49':car?.color??'#898078',
      onPick:()=>{
        onSelect(picked?selected.filter(id=>id!==task.id):[...selected,task.id]);
        if(car)onVehicle(car.id);
      }};
  });
  for(const w of input.warehouses)points.push({id:String(w.id),name:String(w.name??w.id),longitude:w.longitude,
    latitude:w.latitude,crs:w.crs,markerLabel:'仓',color:'#693819'});
  const lines:MapLine[]=[];
  function plot(data:typeof result,previous:boolean){
    for(const route of data.routes){
      const id=route.vehicle_id, car=cars.get(id);
      if(!previous&&!preview&&(providerChanged||changed.has(id)))continue;
      for(const {index,segment} of roadSegments(route)){
        lines.push({id:(previous?'old-':'new-')+id+'-'+index,coordinates:segment.polyline!,crs:segment.crs,
          color:previous?'#7e8998':vehicleId&&vehicleId!==id?'#b9a992':car?.color??'#d66a25',
          label:(previous?'调整前':'当前')+' · '+(car?.plate??id)+' · 第 '+(index+1)+' 段',
          previous, onPick:()=>onVehicle(id)});
      }
    }
  }
  if(old)plot(result,true);
  if(current)plot(preview??result,false);
  return <section className="schedule-map">
    <div className="schedule-actions">
      <label><input type="checkbox" checked={old} onChange={e=>setOld(e.target.checked)}/>调整前 · 灰色</label>
      <label><input type="checkbox" checked={current} onChange={e=>setCurrent(e.target.checked)}/>当前 · 彩色</label>
      {vehicleId&&<b>已联动 {cars.get(vehicleId)?.plate??vehicleId}</b>}
      <span>点线路查看专线，点击或框选门店可追加到已选范围 · 已选 {selected.length} 家</span>
    </div>
    {!lines.length&&<p>暂无可展示的道路轨迹。模拟道路、缺失轨迹和待试算线路不绘制连线。</p>}
    <LocationMap points={points} lines={lines} label="调度轨迹" onBoxSelect={ids=>onSelect([...new Set([...selected,...ids])])}/>
  </section>;
}
