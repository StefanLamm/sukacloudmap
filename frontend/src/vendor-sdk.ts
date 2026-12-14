import coordtransform from 'coordtransform';
import {gcjPoint} from './map-coordinates';
import type {MapLine,MapPoint} from './location-map';

export type VendorConfig = {
  provider:'BAIDU'|'TENCENT';
  crs:'GCJ02'|'BD09';
  attribution:string;
  js_ready:boolean;
  js_key:string|null;
  geocoder_ready:boolean;
};
export const vendorName = {BAIDU:'百度地图', TENCENT:'腾讯地图'};
type Coordinate = [number,number]; // longitude, latitude in the displayed map's native CRS
type Options = Record<string,unknown>;
type BaiduPoint = {lng:number;lat:number};
type BaiduOverlay = {addEventListener(name:string,fn:()=>void):void};
type Baidu = {
  Point:new(lng:number,lat:number)=>BaiduPoint;
  Map:new(canvas:HTMLElement)=>{
    addEventListener(name:string,fn:(e:{point?:BaiduPoint})=>void):void;
    centerAndZoom(point:BaiduPoint,zoom:number):void;
    pointToPixel?(p:BaiduPoint):{x:number;y:number};getCenter():BaiduPoint;
    setViewport(points:BaiduPoint[],options:Options):void;
    zoomIn():void;zoomOut():void;checkResize?():void;
    addOverlay(overlay:BaiduOverlay):void;clearOverlays():void;destroy?():void;
  };
  Marker:new(point:BaiduPoint,options:Options)=>BaiduOverlay&{getPosition():BaiduPoint};
  Polyline:new(path:BaiduPoint[],options:Options)=>BaiduOverlay;
  Size:new(w:number,h:number)=>unknown;
  Icon:new(url:string,size:unknown,options:Options)=>unknown;
};
type TencentPoint = {getLng():number;getLat():number};
type TencentLayerOptions = {geometries:{id:string;position?:TencentPoint;paths?:TencentPoint[]}[];map:unknown;styles:Options};
type TencentLayer = {
  setMap(map:null):void;
  on(name:string,fn:(event:{geometry:{id:string}})=>void):void;
};
type Tencent = {
  LatLng:new(lat:number,lng:number)=>TencentPoint;
  LatLngBounds:new(sw:TencentPoint,ne:TencentPoint)=>unknown;
  Map:new(canvas:HTMLElement,options:Options)=>{
    on(name:string,fn:(event:{latLng?:TencentPoint})=>void):void;
    projectToContainer?(p:TencentPoint):{x:number;y:number};getCenter():TencentPoint;setCenter(point:TencentPoint):void;
    getZoom():number;setZoom(level:number):void;fitBounds(bounds:unknown,options:Options):void;
    resize?():void;destroy():void;
  };
  MultiMarker:new(options:TencentLayerOptions)=>TencentLayer;
  MultiPolyline:new(options:TencentLayerOptions)=>TencentLayer;
  MarkerStyle:new(options:Options)=>unknown;
  PolylineStyle:new(options:Options)=>unknown;
};
declare global {
  interface Window {
    BMap?:Baidu;
    TMap?:Tencent;
    [callback:`__sukaVendorReady_${number}`]:(()=>void)|undefined;
  }
}

type SDK = {provider:'BAIDU';api:Baidu}|{provider:'TENCENT';api:Tencent};
let sequence=0;
const scripts = new Map<string,{key:string;request:Promise<SDK>}>();

export function loadVendor({provider,js_ready,js_key:key}:VendorConfig):Promise<SDK>{
  const name=vendorName[provider];
  if(!js_ready||!key)return Promise.reject(new Error(name+'尚未配置浏览器 Key，请联系管理员。'));
  const existing=scripts.get(provider);
  // A loaded JS SDK cannot be rebound to another account in the same document.
  if(existing){
    if(existing.key!==key)return Promise.reject(new Error(name+'配置已切换，请保存当前编辑后刷新页面。'));
    return existing.request;
  }
  const request=new Promise<SDK>((resolve,reject)=>{
    const script=document.createElement('script');
    const callback=`__sukaVendorReady_${++sequence}` as const;
    let settled=false;
    function finish(sdk?:SDK){
      if(settled)return;
      settled=true;
      window.clearTimeout(timeout);
      script.onerror=null;
      // Ignore late JSONP callbacks without resolving a new attempt.
      const ignore=()=>{};
      window[callback]=ignore;
      window.setTimeout(()=>{if(window[callback]===ignore)delete window[callback];},60000);
      if(sdk){resolve(sdk);return;}
      script.remove();
      reject(new Error(name+'加载失败，请检查网络、浏览器 Key 和域名授权。若刚切换地图，请保存当前编辑后刷新页面。'));
    }
    const timeout=window.setTimeout(()=>finish(),45000);
    window[callback]=()=>{
      if(provider==='BAIDU'&&window.BMap?.Map)finish({provider,api:window.BMap});
      else if(provider==='TENCENT'&&window.TMap?.Map)finish({provider,api:window.TMap});
      else finish();
    };
    script.onerror=()=>finish();
    script.async=true;
    script.src=provider==='BAIDU'
      ?'https://api.map.baidu.com/api?'+new URLSearchParams({v:'4.0',ak:key,callback})
      :'https://map.qq.com/api/gljs?'+new URLSearchParams({v:'1.exp',key,callback});
    document.head.appendChild(script);
  });
  scripts.set(provider,{key,request});
  void request.catch(()=>scripts.delete(provider));
  return request;
}

function position(longitude:unknown,latitude:unknown,crs:unknown,target:VendorConfig['crs']):Coordinate|null{
  const p=gcjPoint({longitude,latitude,crs});
  if(!p)return null;
  if(target==='GCJ02')return [p[0],p[1]];
  // Do not round-trip a native Baidu coordinate through GCJ-02.
  return crs==='BD09'?[Number(longitude),Number(latitude)]:coordtransform.gcj02tobd09(p[0],p[1]);
}

export function mapFeatures(points:MapPoint[],lines:MapLine[],target:VendorConfig['crs']){
  const pins=points.flatMap(p=>{
    const location=position(p.longitude,p.latitude,p.crs,target);
    const description=[p.code,p.name,p.address].filter(Boolean).join(' · ');
    return location?[{location,description,icon:pinIcon(p),...(p.onPick?{id:p.id,onPick:p.onPick}:{})}]:[];
  });
  const paths=lines.flatMap(line=>{
    const path:Coordinate[]=[];
    for(const pair of line.coordinates){
      const p=Array.isArray(pair)&&pair.length===2?position(pair[0],pair[1],line.crs,target):null;
      if(!p)return []; // No straight-line bridge over a missing segment.
      path.push(p);
    }
    return path.length>=2?[{path,color:line.color,description:line.label,...(line.onPick?{onPick:line.onPick,previous:line.previous}:{})}]:[];
  });
  const positions=pins.map(p=>p.location).concat(paths.flatMap(p=>p.path));
  const bounds=positions.reduce(([x,y,u,v],[lng,lat])=>
    [Math.min(x,lng),Math.min(y,lat),Math.max(u,lng),Math.max(v,lat)],
    [Infinity,Infinity,-Infinity,-Infinity]);
  return {pins,paths,bounds:positions.length?bounds:null};
}

function pinIcon(point:MapPoint){
  const color=point.color&&/^#[0-9a-f]{6}$/i.test(point.color)?point.color:'#cf671f';
  const label=point.markerLabel&&/^(仓|✓|[0-9]{1,4})$/.test(point.markerLabel)?point.markerLabel:'●';
  const svg=`<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32"><circle cx="16" cy="16" r="14" stroke="#fff" stroke-width="2" fill="${color}"/><text x="16" y="20" fill="#fff" font-family="sans-serif" font-weight="bold" text-anchor="middle" font-size="${label.length>3?9:12}">${label}</text></svg>`;
  return 'data:image/svg+xml;charset=utf-8,'+encodeURIComponent(svg);
}

type Callbacks = {pick:(p:Coordinate,action:string)=>void;loaded:()=>void;inspect:(text:string)=>void};
export type VendorMap = {
  project?:(pt:Coordinate)=>{x:number;y:number}|undefined;
  center:()=>Coordinate;zoom:(step:number)=>void;resize:()=>void;destroy:()=>void;
  render:(data:ReturnType<typeof mapFeatures>,editable:boolean)=>void;
};

export function createVendorMap(sdk:SDK,canvas:HTMLElement,events:Callbacks):VendorMap{
  let previous='';
  if(sdk.provider==='BAIDU'){
    const B=sdk.api, map=new B.Map(canvas);
    const point=([lng,lat]:Coordinate)=>new B.Point(lng,lat);
    const read=(p:BaiduPoint):Coordinate=>[p.lng,p.lat];
    map.addEventListener('load',events.loaded);
    map.addEventListener('click',e=>{if(e.point)events.pick(read(e.point),'点击选点');});
    map.centerAndZoom(new B.Point(120.58,31.30),11);
    return {
      project:p=>map.pointToPixel?.(point(p)),
      center:()=>read(map.getCenter()),zoom:step=>step>0?map.zoomIn():map.zoomOut(),
      resize:()=>map.checkResize?.(),destroy:()=>{map.clearOverlays();map.destroy?.();},
      render({pins,paths,bounds},editable){
        map.clearOverlays();
        for(const line of paths){
          const overlay=new B.Polyline(line.path.map(point),{strokeWeight:line.previous?8:5,strokeStyle:line.previous?'dashed':'solid',strokeOpacity:line.previous?.6:.9,strokeColor:line.color});
          overlay.addEventListener('click',line.onPick??(()=>events.inspect(line.description)));
          map.addOverlay(overlay);
        }
        for(const p of pins){
          const icon=new B.Icon(p.icon,new B.Size(32,32),{anchor:new B.Size(16,16)});
          const marker=new B.Marker(point(p.location),{icon,enableDragging:editable});
          if(editable)marker.addEventListener('dragend',()=>events.pick(read(marker.getPosition()),'拖拽校正'));
          else marker.addEventListener('click',p.onPick??(()=>events.inspect(p.description)));
          map.addOverlay(marker);
        }
        if(bounds&&previous!==bounds.join()){
          previous=bounds.join();
          const [x,y,u,v]=bounds;
          if(x===u&&y===v)map.centerAndZoom(new B.Point(x,y),15);
          else map.setViewport([new B.Point(x,y),new B.Point(u,v)],{margins:[35,35,35,35]});
        }
      }
    };
  }
  const T=sdk.api;
  const point=([lng,lat]:Coordinate)=>new T.LatLng(lat,lng);
  const read=(p:TencentPoint):Coordinate=>[p.getLng(),p.getLat()];
  const map=new T.Map(canvas,{center:point([120.58,31.30]),zoom:11,showControl:false,scrollable:false});
  const layers:TencentLayer[]=[];
  const clear=()=>layers.splice(0).forEach(layer=>layer.setMap(null));
  map.on('tilesloaded',events.loaded);
  map.on('click',e=>{if(e.latLng)events.pick(read(e.latLng),'点击选点');});
  return {
    project:p=>map.projectToContainer?.(point(p)),
    center:()=>read(map.getCenter()),zoom:step=>map.setZoom(map.getZoom()+step),
    resize:()=>map.resize?.(),destroy:()=>{clear();map.destroy();},
    render({pins,paths,bounds}){
      clear();
      if(paths.length){
        const styles=Object.fromEntries(paths.map((p,i)=>[i,new T.PolylineStyle({color:p.color,width:p.previous?9:5,...(p.previous?{dashArray:[7,5]}:{})})]));
        const geometries=paths.map((p,i)=>({id:String(i),styleId:String(i),paths:p.path.map(point)}));
        const overlay=new T.MultiPolyline({map,styles,geometries});
        layers.push(overlay);
        overlay.on('click',e=>{const item=paths[Number(e.geometry.id)];if(item.onPick)item.onPick();else events.inspect(item.description);});
      }
      if(pins.length){
        const styles=Object.fromEntries(pins.map((p,i)=>[i,new T.MarkerStyle({width:32,height:32,anchor:{x:16,y:16},src:p.icon})]));
        const geometries=pins.map((p,i)=>({id:String(i),styleId:String(i),position:point(p.location)}));
        const overlay=new T.MultiMarker({map,styles,geometries});
        layers.push(overlay);
        overlay.on('click',e=>{const item=pins[Number(e.geometry.id)];if(item.onPick)item.onPick();else events.inspect(item.description);});
      }
      if(bounds&&previous!==bounds.join()){
        previous=bounds.join();
        const [x,y,u,v]=bounds;
        if(x===u&&y===v){map.setCenter(point([x,y]));map.setZoom(15);}
        else map.fitBounds(new T.LatLngBounds(point([x,y]),point([u,v])),{padding:35});
      }
    }
  };
}
