import React from 'react';
import {fireEvent, render, screen, waitFor, within} from '@testing-library/react';
import {beforeEach, expect, it, vi} from 'vitest';
import {App} from './main';
import {MapProfiles} from './map-profiles';
import {DiscardConfirmation, editorLeaveDecision} from './unsaved';

const api = vi.hoisted(() => vi.fn());
vi.mock('./api', () => ({api, ApiError: class extends Error {}, setCsrf: vi.fn()}));
vi.mock('./master-data', () => ({MasterDataPage: () => null}));
vi.mock('./planning', () => ({PlanningPage: () => null}));

const system = {id: 'default', name: '系统默认', provider: 'AMAP', pending: false,
  web_ready: true, js_ready: true, has_web_key: false, has_js_key: false};
const named = {...system, id: '123', name: '苏州仓', has_web_key: true};
const profiles = {items: [system,named], revision: 7, active_id: system.id, active_name: system.name, active_provider: system.provider};
const switched = {...profiles, active_id: named.id, active_name: named.name, revision: 8};
const notify = vi.fn();
const reload = vi.fn();
const start = async () => {
  render(<><MapProfiles notify={notify} reload={reload}/><DiscardConfirmation/></>);
  await screen.findByRole('listitem', {name: system.name});
};
const row = (name: string) => within(screen.getByRole('listitem',{name}));
const click = (name: string) => fireEvent.click(screen.getByRole('button',{name}));
const fill = (name: string, value: string) => fireEvent.change(screen.getByLabelText(name), {target: {value}});
const button = (name: string, label: string) => row(name).getByRole('button',{name:label}) as HTMLButtonElement;

beforeEach(() => {
  history.replaceState(null, '', '/');
  api.mockReset().mockResolvedValue(profiles);
  reload.mockClear();
  notify.mockClear();
});

it.each([true,false])('管理员限定的菜单和直达页，is_admin=%s', async admin => {
  history.replaceState(null, '', '/api-keys');
  api.mockImplementation(async (path:string) => {
    if (path === '/auth/me') return {account:{display_name:'测试',is_admin:admin},csrf_token:'test'};
    if (path === '/runtime') return {test_fixture: false,label:''};
    if (path.startsWith('/workspace/records')) return {items:[],total:0};
    return profiles;
  });
  render(<App/>);
  await screen.findByRole('heading',{name:admin ? 'API接口':'共享工作区'});
  expect(!!screen.queryByRole('button',{name:'API接口'})).toBe(admin);
  expect(api.mock.calls.some(([p])=>p==='/maps/profiles')).toBe(admin);
});

it('仅保存时不切换地图，密钥以掩码输入，保存后清空输入框并隐藏密钥',async()=>{
  await start();
  click('新增配置');
  fill('配置名称',' 新仓库 ');
  const web=screen.getByLabelText('Web 服务 Key') as HTMLInputElement;
  expect(web.type).toBe('password');
  fill('Web 服务 Key',' stored-web ');
  click('仅保存');
  await waitFor(()=>expect(screen.queryByRole('dialog')).toBeNull());
  expect(api).toHaveBeenLastCalledWith('/maps/profiles','POST',{name:'新仓库',provider:'AMAP',web_key:'stored-web',apply:false,expected_revision:7});
  expect(reload).not.toHaveBeenCalled();
  expect(notify).toHaveBeenCalledWith(expect.stringContaining('已保存'));
  expect(document.body.innerHTML).not.toContain('stored-web');
  expect(button(system.name,'已应用').disabled).toBe(true);
});

it('校验高德凭证并允许保存后立即切换，重载前撤销未保存拦截',async()=>{
  await start();
  click('新增配置');
  fill('配置名称','路测专用');
  click('仅保存');
  expect(screen.getByRole('alert').textContent).toContain('Web 服务');
  fill('JS API Key','browser');
  click('仅保存');
  expect(screen.getByRole('alert').textContent).toContain('成对');
  expect(api).toHaveBeenCalledTimes(1);
  fill('安全密钥','paired');
  reload.mockImplementationOnce(()=>expect(editorLeaveDecision()).toBe(true));
  click('保存并应用');
  await waitFor(()=>expect(reload).toHaveBeenCalledTimes(1));
  expect(api).toHaveBeenLastCalledWith('/maps/profiles','POST',{name:'路测专用',provider:'AMAP',js_key:'browser',security_code:'paired',apply:true,expected_revision:7});
});

it('编辑当前配置时留空保留 Key，显示待应用状态，点击应用才启用', async()=>{
  api.mockResolvedValueOnce(switched);
  await start();
  fireEvent.click(button(named.name,'编辑'));
  expect((screen.getByLabelText('Web 服务 Key') as HTMLInputElement).value).toBe('');
  fill('配置名称','园区仓');
  api.mockResolvedValueOnce({...switched,items:[system,{...named,name:'园区仓',pending:true}],revision:9});
  click('仅保存');
  await screen.findByText('修改待应用');
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123','PATCH',{expected_revision:8,name:'园区仓',provider:'AMAP',apply:false});
  expect(screen.getByRole('heading',{name:named.name})).toBeTruthy();
  expect(reload).not.toHaveBeenCalled();
  expect(button('园区仓','删除').disabled).toBe(false);
  fireEvent.click(button('园区仓','应用'));
  await waitFor(()=>expect(reload).toHaveBeenCalledTimes(1));
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123/apply','POST',{expected_revision:9});
});

it.each([
  ['BAIDU','百度浏览器端 AK','百度服务端 AK'],
  ['TENCENT','腾讯 JS API Key','腾讯 WebService API Key'],
])('切换至 %s 不携带高德密钥，要求浏览器 Key，提示算路权限',async(provider,browserLabel,webLabel)=>{
  await start();
  fireEvent.click(button(named.name,'编辑'));
  fill('JS API Key','old-js');
  fill('安全密钥','old-secret');
  fill('Web 服务 Key','old-web');
  fill('地图服务',provider);
  expect((screen.getByLabelText(browserLabel) as HTMLInputElement).value).toBe('');
  expect((screen.getByLabelText(webLabel) as HTMLInputElement).value).toBe('');
  expect(screen.queryByLabelText('安全密钥')).toBeNull();
  expect(screen.getByText(/普通驾车和货车算路/)).toBeTruthy();
  fill(webLabel,'new-web');
  click('保存并应用');
  expect(screen.getByRole('alert').textContent).toContain(browserLabel);
  fill(browserLabel,'new-js');
  click('保存并应用');
  await waitFor(()=>expect(reload).toHaveBeenCalledTimes(1));
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123','PATCH',{expected_revision:7,name:named.name,provider,js_key:'new-js',web_key:'new-web',apply:true});
});

it('开放地图不提交此前输入的密钥',async()=>{
  await start();
  fireEvent.click(button(named.name,'编辑'));
  fill('Web 服务 Key','old-web');
  fill('地图服务','OPEN');
  expect(screen.getByText(/保存后将移除/)).toBeTruthy();
  expect(screen.queryByLabelText('Web 服务 Key')).toBeNull();
  click('仅保存');
  await waitFor(()=>expect(screen.queryByRole('dialog')).toBeNull());
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123','PATCH',{expected_revision:7,name:named.name,provider:'OPEN',apply:false});
});

it('系统默认只读并可恢复，失败不误报已切换',async()=>{
  api.mockResolvedValueOnce(switched);
  await start();
  expect(row(system.name).queryByRole('button',{name:'编辑'})).toBeNull();
  expect(row(system.name).queryByRole('button',{name:'删除'})).toBeNull();
  api.mockRejectedValueOnce(new Error('内容已更新，请刷新'));
  fireEvent.click(button(system.name,'应用'));
  expect((await screen.findByRole('alert')).textContent).toContain('请刷新');
  expect(reload).not.toHaveBeenCalled();
  expect(button(named.name,'已应用').disabled).toBe(true);
  fireEvent.click(button(system.name,'应用'));
  await waitFor(()=>expect(reload).toHaveBeenCalledTimes(1));
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/default/apply','POST',{expected_revision:8});
});

it('取消编辑时拦截未保存的密钥，删除需要二次确认',async()=>{
  await start();
  fireEvent.click(button(named.name,'编辑'));
  fill('Web 服务 Key','unsaved');
  click('取消');
  click('继续编辑');
  expect((screen.getByLabelText('Web 服务 Key') as HTMLInputElement).value).toBe('unsaved');
  click('取消');
  click('放弃修改并继续');
  await waitFor(()=>expect(screen.queryByRole('dialog')).toBeNull());
  fireEvent.click(button(named.name,'删除'));
  expect(api).toHaveBeenCalledTimes(1);
  api.mockResolvedValueOnce({...profiles,items:[system],revision:8});
  click('确认删除');
  await waitFor(()=>expect(screen.queryByRole('listitem',{name:named.name})).toBeNull());
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123?expected_revision=7','DELETE');
});

it('从系统默认预选厂商并另存为自建配置，不修改默认项', async()=>{
  api.mockResolvedValueOnce({...profiles, items:[{...system,provider:'TENCENT'}],active_provider:'TENCENT'});
  await start();
  fireEvent.click(button(system.name,'编辑为新配置'));
  expect((screen.getByLabelText('地图服务') as HTMLSelectElement).value).toBe('TENCENT');
  expect((screen.getByLabelText('腾讯 JS API Key') as HTMLInputElement).value).toBe('');
  fill('配置名称','测试仓');
  fill('腾讯 JS API Key','test-public');
  click('仅保存');
  await waitFor(()=>expect(screen.queryByRole('dialog')).toBeNull());
  expect(api).toHaveBeenLastCalledWith('/maps/profiles','POST',{expected_revision:7,name:'测试仓',provider:'TENCENT',js_key:'test-public',apply:false});
  expect(reload).not.toHaveBeenCalled();
});

it('删除使用中的配置需确认，取消后保持原样，待应用改名会标明当前使用的名称',async()=>{
  api.mockResolvedValueOnce({...switched,items:[system,{...named,name:'新名称',pending:true}]});
  await start();
  fireEvent.click(button('新名称','删除'));
  const dialog=within(screen.getByRole('dialog'));
  expect(dialog.getByText(/苏州仓.*尚未应用/)).toBeTruthy();
  expect(dialog.getAllByRole('option')).toHaveLength(1);
  click('取消');
  expect(api).toHaveBeenCalledTimes(1);
  fireEvent.click(button('新名称','删除'));
  click('切换并删除');
  await waitFor(()=>expect(reload).toHaveBeenCalledWith(true));
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123?expected_revision=8&replacement_id=default','DELETE');
});

it('可选择替代配置，删除失败时保留列表及选择，重试成功才刷新',async()=>{
  const other={...named,name:'备选',id:'456',provider:'BAIDU',web_ready:false};
  api.mockResolvedValueOnce({...switched,items:[system,named,other]});
  await start();
  fireEvent.click(button(named.name,'删除'));
  expect(screen.getAllByRole('option')).toHaveLength(2);
  fill('删除后全团队切换至','456');
  expect(screen.getByText(/缺少服务端密钥/)).toBeTruthy();
  api.mockRejectedValueOnce(new Error('替代配置失效'));
  click('切换并删除');
  expect((await screen.findByRole('alert')).textContent).toContain('替代配置失效');
  expect(reload).not.toHaveBeenCalled();
  expect(button(named.name,'已应用')).toBeTruthy();
  expect(api).toHaveBeenCalledTimes(2);
  api.mockResolvedValueOnce({...profiles,active_id:other.id,active_name:other.name,active_provider:'BAIDU',items:[system,other],revision:9});
  click('切换并删除');
  await waitFor(()=>expect(reload).toHaveBeenCalledWith(true));
  expect(api).toHaveBeenLastCalledWith('/maps/profiles/123?expected_revision=8&replacement_id=456','DELETE');
  expect(screen.queryByRole('listitem',{name:named.name})).toBeNull();
  expect(button(other.name,'已应用').disabled).toBe(true);
});
