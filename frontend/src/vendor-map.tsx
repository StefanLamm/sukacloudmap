import React,{useCallback,useEffect,useId,useMemo,useRef,useState} from 'react';
import {MapPin,Search} from 'lucide-react';
import {api} from './api';
import {ErrorMessage,Spinner} from './ui';
import {MapSelection} from './map-selection';
import {MapViewport} from './map-viewport';
import {locationFields} from './location-value';
import type {LocationMapProps,LocationValue} from './location-map';
import {createVendorMap,loadVendor,mapFeatures,vendorName} from './vendor-sdk';
import type {VendorConfig,VendorMap} from './vendor-sdk';

type Place=LocationValue&{name:string;address:string};
type Props=LocationMapProps&{config:VendorConfig};

function VendorSearch({config,disabled,onChange}:Props){
  const id=useId();
  const [query,setQuery]=useState('');
  const [results,setResults]=useState<Place[]|null>(null);
  const [searching,setSearching]=useState(false);
  const [error,setError]=useState('');
  const name=vendorName[config.provider];
  const controller=useRef<AbortController|null>(null);
  useEffect(()=>()=>controller.current?.abort(),[config]);
  if(!config.geocoder_ready)return <p className="map-privacy">{name}可手动选点。如需文字搜索，请管理员在「API接口」中配置该地图的 Web 服务 Key。</p>;
  const unavailable=disabled||searching||query.trim().length<2;
  async function search(){
    if(unavailable)return;
    const request=new AbortController();
    controller.current?.abort();
    controller.current=request;
    setSearching(true);setResults(null);setError('');
    try{
      const params=new URLSearchParams({q:query.trim(),provider:config.provider});
      const response=await api<{items:Place[];notice?:string}>('/maps/search?'+params,'GET',undefined,request.signal);
      if(!request.signal.aborted){setResults(response.items);setError(response.notice??'');}
    }catch(e){
      if(!request.signal.aborted)setError(e instanceof Error?e.message:name+'搜索失败，请重试。');
    }finally{
      if(!request.signal.aborted)setSearching(false);
    }
  }
  return <>
    <label htmlFor={id}>{name}文字搜索位置</label>
    <div className="location-search">
      <input id={id} maxLength={200} placeholder="输入城市、街道、门牌或地点名称" value={query} disabled={disabled||searching}
        onChange={e=>{setQuery(e.target.value);setResults(null);setError('');}}
        onKeyDown={e=>{if(e.key==='Enter'&&!e.nativeEvent.isComposing){e.preventDefault();void search();}}}/>
      <button type="button" className="button secondary" disabled={unavailable} onClick={()=>void search()}>
        {searching?<Spinner/>:<Search size={15}/>} 搜索位置
      </button>
    </div>
    <p className="map-privacy">搜索文字将发送至{name}，选择结果后请核对地址。</p>
    <ErrorMessage text={error}/>
    {results&&<div className="place-results" aria-live="polite">
      {results.length?results.map((place,i)=><button key={i} type="button" disabled={disabled} onClick={()=>{
        onChange?.(locationFields(place));setQuery(place.name);setResults(null);
      }}><MapPin size={15}/><span><b>{place.name}</b><small>{place.address}</small></span><span>选用</span></button>):
        <p>未找到匹配地点，请补充完整地址，或在地图上选点。</p>}
    </div>}
  </>;
}

export function VendorLocationMap({config,onBoxSelect,points,lines,value,onChange,disabled=false,label='位置地图'}:Props){
  const canvas=useRef<HTMLDivElement>(null);
  const [map,setMap]=useState<VendorMap|null>(null);
  const [loaded,setLoaded]=useState(false);
  const [reload,setReload]=useState(0);
  const [error,setError]=useState('');
  const [detail,setDetail]=useState('');
  const name=vendorName[config.provider];
  const current=useRef({onChange,disabled,value});
  current.current={onChange,disabled,value};
  const data=useMemo(()=>mapFeatures(value?[{id:'editing',name:'当前选择位置',...value}]:points??[],lines??[],config.crs),
    [points,lines,value,config.crs]);
  const editable=Boolean(onChange)&&!disabled;
  const pick=useCallback(([lng,lat]:[number,number],action:string)=>{
    const {onChange,disabled,value}=current.current;
    if(disabled||!onChange||!Number.isFinite(lng)||!Number.isFinite(lat)||Math.abs(lng)>180||Math.abs(lat)>90)return;
    onChange({longitude:lng.toFixed(8),latitude:lat.toFixed(8),crs:config.crs,
      location_source:name+action,...(value?.address?{address:value.address}:{})});
  },[name,config.crs]);

  useEffect(()=>{
    let active=true,instance:VendorMap|undefined,timer:number|undefined;
    const element=canvas.current!;
    setError('');setMap(null);setLoaded(false);
    loadVendor(config).then(sdk=>{
      if(!active)return;
      timer=window.setTimeout(()=>{
        if(active)setError(name+'底图连接超时，请检查网络和授权。已有位置会保留。');
      },45000);
      instance=createVendorMap(sdk,element,{
        pick:(p,action)=>{if(active)pick(p,action);},
        loaded:()=>{if(active){window.clearTimeout(timer);setLoaded(true);}},
        inspect:text=>{if(active)setDetail(text);}
      });
      setMap(instance);
    },e=>{
      if(active)setError(e instanceof Error?e.message:name+'加载失败，请重新加载地图。');
    }).catch(()=>{
      window.clearTimeout(timer);
      if(active)setError(name+'初始化失败，请检查浏览器图形支持和地图授权。');
    });
    return ()=>{
      active=false;window.clearTimeout(timer);
      instance?.destroy();
      element.replaceChildren();
    };
  },[config,reload,pick]);

  useEffect(()=>{
    setDetail('');
    if(!map)return;
    try{map.render(data,editable);}
    catch{setError(name+'标记或轨迹绘制失败，请重新加载地图。');}
  },[map,data,editable]);

  return <section className="location-widget" aria-label={label}>
    {onChange&&<VendorSearch config={config} onChange={onChange} disabled={disabled}/>}
    <ErrorMessage text={error}/>
    <MapViewport label={label} ready={Boolean(map)} onZoomIn={()=>map?.zoom(1)} onZoomOut={()=>map?.zoom(-1)} onResize={()=>map?.resize()}>
      <div ref={canvas} role="region" aria-label={label+'画布'} className="location-map-canvas"/>
      {onBoxSelect&&map&&<MapSelection onSelect={onBoxSelect} canvas={canvas} project={()=>data.pins.flatMap(pin=>{
        if(!pin.id)return [];
        const pixel=map.project?.(pin.location);
        if(!pixel)throw Error();
        return [{id:pin.id,x:pixel.x,y:pixel.y}];
      })}/>}
    </MapViewport>
    {!loaded&&!error&&<div className="map-loading"><Spinner/> 正在加载{name}</div>}
    {error&&<button className="text-button" type="button" onClick={()=>setReload(n=>n+1)}>重新加载地图</button>}
    {detail&&<p className="map-coordinates" role="status">{detail}</p>}
    <div className="map-caption">{onChange?<><span>在{name}上点击选点，调整后请核对文字地址。</span>
      <button className="text-button" type="button" disabled={!map||disabled} onClick={()=>map&&pick(map.center(),'中心选点')}>使用地图中心</button></>:
      <span>{name} · {loaded&&!error?'已显示':'线路数据包含'} {data.pins.length} 个位置、{data.paths.length} 段道路轨迹
        {(points?.length??0)>data.pins.length&&`，${points!.length-data.pins.length} 条资料尚未关联坐标`}。点击标记或轨迹查看详情。</span>}</div>
    {value&&<p className="map-coordinates">{value.longitude&&value.latitude?`${value.longitude}, ${value.latitude} · ${value.crs}`:'尚未关联位置'}
      {value.crs!==config.crs&&value.longitude&&`（地图显示已转换，重新选点后保存为 ${config.crs}）`}</p>}
  </section>;
}
