import React from 'react';
import {act,fireEvent,render,screen,waitFor} from '@testing-library/react';
import {afterEach,beforeEach,expect,it,vi} from 'vitest';
import {mapFeatures} from './vendor-sdk';
import type {VendorConfig} from './vendor-sdk';
import coordtransform from 'coordtransform';

const mock=vi.hoisted(()=>vi.fn());
vi.mock('./api',()=>({api:mock}));
const config:VendorConfig={provider:'BAIDU',crs:'BD09',js_ready:true,geocoder_ready:true,js_key:'BROWSER_ONLY',attribution:'百度地图'};
const tencent:VendorConfig={...config,provider:'TENCENT',crs:'GCJ02',attribution:'腾讯地图'};
const point={id:'s',name:'苏州店',markerLabel:'3',color:'#dd5121',longitude:120.5,latitude:31.2,crs:'GCJ02'};
const line={id:'l',color:'#4512fe',label:'首段',crs:'GCJ02',coordinates:[[120.5,31.2],[121,31]]};
const value={longitude:'120.5',latitude:'31.2',crs:'BD09',location_source:'已有位置',address:'门店原地址'};
function script(){return document.head.querySelector('script[async],script[src*="callback="]') as HTMLScriptElement;}
function complete(){
  const key=new URL(script().src).searchParams.get('callback') as `__sukaVendorReady_${number}`;
  window[key]!();
}

class Emitter {
  handlers:Record<string,(e:any)=>void>={};
  on=(name:string,fn:(e:any)=>void)=>{this.handlers[name]=fn;};
  addEventListener=this.on;
}
class BPoint {constructor(public lng:number,public lat:number){}}
class TPoint {
  constructor(public lat:number,public lng:number){}
  getLat(){return this.lat;}
  getLng(){return this.lng;}
}
let baidu:BMap, tmap:TMap;
const markers:BMarker[]=[],paths:BLine[]=[],layers:TLayer[]=[];
class BMap extends Emitter {
  constructor(){super();baidu=this;}
  centerAndZoom=vi.fn(()=>this.handlers.load({}));setViewport=vi.fn();clearOverlays=vi.fn();
  getCenter(){return new BPoint(123,32);}
  addOverlay=vi.fn();destroy=vi.fn();zoomIn=vi.fn();zoomOut=vi.fn();
}
class BMarker extends Emitter {
  constructor(public p:BPoint,public opts:Record<string,unknown>){super();markers.push(this);}
  getPosition(){return new BPoint(121,35);}
}
class BLine extends Emitter {
  constructor(public path:BPoint[]){super();paths.push(this);}
}
class TMap extends Emitter {
  constructor(){super();tmap=this;queueMicrotask(()=>this.handlers.tilesloaded({}));}
  getCenter(){return new TPoint(33,122);}
  getZoom(){return 11;}
  setZoom=vi.fn();setCenter=vi.fn();fitBounds=vi.fn();destroy=vi.fn();
}
class TLayer extends Emitter {
  constructor(public opts:{geometries:{id:string;position?:{getLng():number;getLat():number};paths?:{getLng():number;getLat():number}[]}[]}){super();layers.push(this);}
  setMap=vi.fn();
}
const baiduSDK={Point:BPoint,Map:BMap,Marker:BMarker,Polyline:BLine,Size:class{},Icon:class{}};
const tencentSDK={Map:TMap,LatLng:TPoint,LatLngBounds:class{},MarkerStyle:class{},PolylineStyle:class{},MultiPolyline:TLayer,MultiMarker:TLayer};

let LocationMap:typeof import('./location-map').LocationMap;
let VendorLocationMap:typeof import('./vendor-map').VendorLocationMap;
beforeEach(async()=>{
  vi.resetModules();
  // Simulate a fresh document, including its document-scoped SDK promise.
  delete window.BMap;delete window.TMap;
  ({LocationMap}=await import('./location-map'));
  ({VendorLocationMap}=await import('./vendor-map'));
  mock.mockReset();markers.length=0;paths.length=0;layers.length=0;
});
afterEach(()=>{script()?.remove();vi.unstubAllGlobals();});

it('百度和腾讯多地图各自只加载一个浏览器 SDK，不能将新 Key 绑定到旧实例',async()=>{
  const {loadVendor}=await import('./vendor-sdk');
  for(const c of [config,tencent]){
    const promise=loadVendor(c);
    expect(loadVendor(c)).toBe(promise);
    const url=new URL(script().src);
    const isBaidu=c.provider==='BAIDU';
    expect(url.origin+url.pathname).toBe(isBaidu?'https://api.map.baidu.com/api':'https://map.qq.com/api/gljs');
    expect(url.searchParams.get(isBaidu?'ak':'key')).toBe(c.js_key);
    await expect(loadVendor({...c,js_key:'NEW_KEY'})).rejects.toThrow('刷新页面');
    window.BMap=baiduSDK;window.TMap=tencentSDK;
    complete();
    await expect(promise).resolves.toMatchObject({provider:c.provider});
    await expect(loadVendor({...c,js_key:'NEW_KEY'})).rejects.toThrow('刷新页面');
    script().remove();
  }
});

it('百度加载失败可重试，标记和整段轨迹转为 BD09，详情仅显示文本',async()=>{
  mock.mockResolvedValue(config);
  const {unmount}=render(<LocationMap points={[point]} lines={[line]}/>);
  await waitFor(()=>expect(script()).toBeTruthy());
  fireEvent.error(script());
  await screen.findByText(/百度地图加载失败/);
  expect(screen.queryByText(/已显示/)).toBeNull();
  fireEvent.click(screen.getByText('重新加载地图'));
  window.BMap=baiduSDK;
  await act(async()=>complete());
  expect(await screen.findByText(/百度地图 · 已显示 1 个位置、1 段道路轨迹/)).toBeTruthy();
  const [lng,lat]=coordtransform.gcj02tobd09(120.5,31.2);
  expect(markers[0].p).toEqual(new BPoint(lng,lat));
  expect(paths[0].path[0]).toEqual(markers[0].p);
  expect(baidu.setViewport).toHaveBeenCalled();
  act(()=>markers[0].handlers.click({}));
  expect(screen.getByRole('status').textContent).toBe('苏州店');
  act(()=>paths[0].handlers.click({}));
  expect(screen.getByRole('status').textContent).toBe('首段');
  fireEvent.click(screen.getByLabelText('放大地图'));
  expect(baidu.zoomIn).toHaveBeenCalledOnce();
  unmount();expect(baidu.destroy).toHaveBeenCalledOnce();
});

it('腾讯地图按纬经顺序创建经纬对象并用已知真实轨迹绘制覆盖物，卸载时释放图层',async()=>{
  mock.mockResolvedValue(tencent);
  const {unmount}=render(<LocationMap points={[point]} lines={[line]}/>);
  await waitFor(()=>expect(script()).toBeTruthy());
  window.TMap=tencentSDK;
  await act(async()=>complete());
  await screen.findByText(/腾讯地图 · 已显示 1 个位置、1 段道路轨迹/);
  expect(layers[0].opts.geometries[0].paths).toEqual([new TPoint(31.2,120.5),new TPoint(31,121)]);
  expect(layers[1].opts.geometries[0].position).toEqual(new TPoint(31.2,120.5));
  expect(tmap.fitBounds).toHaveBeenCalled();
  act(()=>layers[0].handlers.click({geometry:{id:'0'}}));
  expect(screen.getByRole('status').textContent).toBe('首段');
  fireEvent.click(screen.getByLabelText('缩小地图'));expect(tmap.setZoom).toHaveBeenCalledWith(10);
  unmount();expect(tmap.destroy).toHaveBeenCalledOnce();
  expect(layers[0].setMap).toHaveBeenCalledWith(null);
});

it.each([config,tencent])('$provider 可搜索并选点，使用原生坐标，地址与位置外的字段不会透传',async c=>{
  const change=vi.fn();
  const place={...value,crs:c.crs,name:'测试店',extra:true};
  mock.mockResolvedValue({items:[place]});
  const {rerender}=render(<VendorLocationMap config={c} value={value} onChange={change}/>);
  window.BMap=baiduSDK;window.TMap=tencentSDK;
  await act(async()=>complete());
  await waitFor(()=>expect(screen.getByText('使用地图中心').hasAttribute('disabled')).toBe(false));
  const click=()=>c.provider==='BAIDU'?baidu.handlers.click({point:new BPoint(121.1,31.4)}):tmap.handlers.click({latLng:new TPoint(31.4,121.1)});
  act(click);
  expect(change).toHaveBeenCalledWith(expect.objectContaining({longitude:'121.10000000',latitude:'31.40000000',crs:c.crs,address:'门店原地址'}));
  fireEvent.click(screen.getByText('使用地图中心'));
  expect(change.mock.lastCall?.[0].location_source).toContain('中心选点');
  if(c.provider==='BAIDU'){
    expect(markers[0].p).toEqual(new BPoint(120.5,31.2));
    act(()=>markers[0].handlers.dragend({}));
    expect(change.mock.lastCall?.[0].location_source).toContain('拖拽校正');
  }
  fireEvent.change(screen.getByLabelText(/文字搜索位置/),{target:{value:'苏州店'}});
  fireEvent.click(screen.getByText('搜索位置'));
  fireEvent.click(await screen.findByText('选用'));
  expect(mock.mock.lastCall?.[0]).toContain('&provider='+c.provider);
  expect(change.mock.lastCall?.[0]).toEqual({...value,crs:c.crs});
  change.mockClear();
  rerender(<VendorLocationMap config={c} value={value} onChange={change} disabled/>);
  act(click);expect(change).not.toHaveBeenCalled();
});

it('未配置 Web 服务时仍可手动选点，缺浏览器 Key 明示错误',async()=>{
  render(<VendorLocationMap config={{...config,js_key:null,js_ready:false,geocoder_ready:false}} onChange={()=>{}}/>);
  await screen.findByText(/尚未配置浏览器 Key/);
  expect(screen.getByText(/如需文字搜索/)).toBeTruthy();
  expect(screen.queryByText('搜索位置')).toBeNull();
  expect(script()).toBeNull();
});

it('丢弃无效点和缺失坐标的整段折线，不用直线跨接',()=>{
  const data=mapFeatures([{...point,crs:'unknown'}],[{...line,coordinates:[[120,32],[],[120.5,33]]}],'BD09');
  expect(data).toEqual({pins:[],paths:[],bounds:null});
});

it('没有文字搜索权限时保留手动选点，其他标签页应用配置后保留输入并停用旧地图',async()=>{
  class Channel {
    static instance:Channel;
    onmessage?: (e:{data:string})=>void;
    constructor(){Channel.instance=this;}
    close=vi.fn();
  }
  vi.stubGlobal('BroadcastChannel',Channel);
  const change=vi.fn();
  mock.mockResolvedValue({...tencent,geocoder_ready:false});
  const {unmount}=render(<LocationMap value={value} onChange={change}/>);
  await waitFor(()=>expect(script()).toBeTruthy());
  window.TMap=tencentSDK;
  await act(async()=>complete());
  expect(screen.queryByText('搜索位置')).toBeNull();
  expect(screen.getByText(/如需文字搜索/)).toBeTruthy();
  fireEvent.click(screen.getByText('使用地图中心'));
  expect(change).toHaveBeenCalledWith(expect.objectContaining({longitude:'122.00000000',latitude:'33.00000000',crs:'GCJ02'}));
  act(()=>Channel.instance.onmessage?.({data:'applied'}));
  expect(screen.getByText(/请保存当前编辑后刷新页面/)).toBeTruthy();
  expect(tmap.destroy).toHaveBeenCalledOnce();
  act(()=>tmap.handlers.click({latLng:new TPoint(32,122)}));
  expect(change).toHaveBeenCalledOnce();
  unmount();expect(Channel.instance.close).toHaveBeenCalledOnce();
});

it('脚本超时后忽略迟到回调，不提前采纳未初始化的 SDK',async()=>{
  const {loadVendor}=await import('./vendor-sdk');
  vi.useFakeTimers();
  try{
    const first=loadVendor(tencent);
    const old=new URL(script().src).searchParams.get('callback') as `__sukaVendorReady_${number}`;
    const callback=window[old]!;
    const rejected=expect(first).rejects.toThrow('腾讯地图加载失败');
    await vi.advanceTimersByTimeAsync(45000);
    await rejected;
    const second=loadVendor(tencent);
    let settled=false;
    void second.then(()=>{settled=true;});
    window.TMap=tencentSDK;
    callback();
    await Promise.resolve();
    expect(settled).toBe(false);
    complete();
    await expect(second).resolves.toMatchObject({provider:'TENCENT'});
  }finally{vi.clearAllTimers();vi.useRealTimers();}
});
