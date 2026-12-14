import React, {FormEvent, useEffect, useState} from 'react';
import {Check, Globe2, KeyRound, MapPinned, Plus, RefreshCw, ShieldCheck} from 'lucide-react';
import {api} from './api';
import {ErrorMessage, Modal, Spinner} from './ui';
import {confirmDiscard} from './unsaved';
import {notifyMapProviderApplied} from './map-provider-events';
import './map-profiles.css';

const path = '/maps/profiles';
const providers = {AMAP: '高德地图', BAIDU: '百度地图', TENCENT: '腾讯地图', OPEN: 'OpenStreetMap'};
const labels = {
  AMAP: {web: 'Web 服务 Key', js: 'JS API Key'},
  BAIDU: {web: '百度服务端 AK', js: '百度浏览器端 AK'},
  TENCENT: {web: '腾讯 WebService API Key', js: '腾讯 JS API Key'},
};
type Provider = keyof typeof providers;
type Profile = {
  id: string; name: string; provider: Provider; pending: boolean;
  js_ready: boolean; web_ready: boolean; has_web_key: boolean; has_js_key: boolean;
};
type Profiles = {
  revision: number; active_id: string; active_name: string; active_provider: Provider; items: Profile[];
};
type Action = {kind: 'edit'; profile?: Profile} | {kind: 'delete'; profile: Profile};
type Changes = {name: string; provider: Provider; web_key?: string; js_key?: string; security_code?: string; apply: boolean};
type Props = {notify: (message: string) => void; reload?: () => void};

function reloadMapPage() {
  // Both the document's CSP and the already-loaded JS SDK belong to the old provider.
  try { history.replaceState({...history.state, mapApplied: true}, ''); }
  catch { /* A missing toast must not prevent the provider change. */ }
  location.reload();
}

function keyStatus(ready: boolean, custom: boolean) {
  return !ready ? '未配置' : custom ? '已设置' : '系统默认';
}

export function MapProfiles({notify, reload = reloadMapPage}: Props) {
  const [data, setData] = useState<Profiles>();
  const [action, setAction] = useState<Action>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [applied, setApplied] = useState(false);
  // Reload after the editor's unsaved-change guard has unmounted.
  useEffect(() => { if (applied) reload(); }, [applied, reload]);
  useEffect(() => {
    if (history.state?.mapApplied) {
      const {mapApplied, ...other} = history.state;
      history.replaceState(other, '');
      notify('已应用地图配置');
    }
    void load();
  }, []);

  async function run(request: () => Promise<Profiles>, result?: 'saved' | 'applied' | 'deleted') {
    setBusy(true);
    setError('');
    try {
      setData(await request());
      setAction(undefined);
      if (result === 'applied') { notifyMapProviderApplied(); setApplied(true); }
      if (result === 'saved') notify('配置已保存，点击「应用」后生效');
      if (result === 'deleted') notify('已删除地图配置');
    } catch (e) {
      setError(e instanceof Error ? e.message : '操作未完成，请重试。');
    } finally {
      setBusy(false);
    }
  }
  function load() { return run(() => api<Profiles>(path)); }
  function open(next?: Action) { setError(''); setAction(next); }
  function save(changes: Changes) {
    const id = action?.profile?.id;
    return run(() => api<Profiles>(id ? path + '/' + id : path, id ? 'PATCH' : 'POST',
      {...changes, expected_revision: data!.revision}), changes.apply ? 'applied' : 'saved');
  }

  // Keep a direct list-row apply on this page until the server has replied.
  useEffect(() => {
    if (!busy || !data || action) return;
    const wait = (event: Event) => (event as CustomEvent<Promise<boolean>[]>).detail.push(Promise.resolve(false));
    window.addEventListener('suka-before-leave', wait);
    return () => window.removeEventListener('suka-before-leave', wait);
  }, [busy, data, action]);
  const disabled = busy || applied;
  return <div className="map-profiles">
    <div className="page-heading">
      <div><div className="section-kicker">MAP SERVICES</div><h1>API接口</h1>
        <p className="muted">按名称保存多组地图 Key，点击「应用」后全团队切换到所选配置。</p></div>
      <button className="button primary" disabled={disabled || !data} onClick={() => open({kind: 'edit'})}><Plus size={17}/>新增配置</button>
    </div>
    {data && <section className="workspace-banner" aria-label="当前生效的地图配置">
      <span className="banner-icon"><MapPinned size={24}/></span>
      <div><div className="map-current"><span><Check size={14}/>当前使用</span><h2>{data.active_name}</h2></div>
        <p>{providers[data.active_provider]} · 正在计算的任务沿用原配置。切换算路厂商后，排队中的任务需重新提交。</p></div>
    </section>}
    <section className="panel">
      <div className="panel-toolbar">
        <div className="panel-title"><h2>地图配置</h2>{data && <span className="count">{data.items.length}</span>}</div>
        <button className="button secondary" disabled={disabled} onClick={load}><RefreshCw size={14}/>刷新</button>
      </div>
      {!action && <ErrorMessage text={error}/>}
      {!data && busy && <div className="table-empty"><Spinner/>正在读取地图配置</div>}
      {data && <ul className="map-profiles-list">{data.items.map(row => {
        const active = row.id === data.active_id;
        const locked = row.id === 'default';
        return <li key={row.id} aria-label={row.name}>
          <div className="map-profile-label">
            <span className="map-profile-icon">{row.provider === 'OPEN' ? <Globe2 size={18}/> : <KeyRound size={18}/>}</span>
            <div><div className="map-profile-name"><b>{row.name}</b>
              {row.pending ? <small>修改待应用</small> : active && <small><Check size={13}/>使用中</small>}</div>
              <span className="muted">{providers[row.provider]}{locked && ' · 只读'}</span></div>
          </div>
          <div className="map-profile-keys">
            <span>{row.provider === 'OPEN' ? '高德 Web 服务' : labels[row.provider].web} <b>{keyStatus(row.web_ready, row.has_web_key)}</b></span>
            <span>{row.provider === 'OPEN' ? '开放地图无需 Key' : <>{labels[row.provider].js} <b>{keyStatus(row.js_ready, row.has_js_key)}</b></>}</span>
            {(row.provider === 'BAIDU' || row.provider === 'TENCENT') && !row.web_ready &&
              <span className="map-provider-warning">未配置服务端密钥，无法搜索地址或算路</span>}
          </div>
          <div className="map-profile-actions">
            {!locked && <>
              <button className="text-button" disabled={disabled} onClick={() => open({kind: 'edit', profile: row})}>编辑</button>
              <button className="text-button danger-text" disabled={disabled || active} title={active ? '请先应用其他配置' : undefined} onClick={() => open({kind: 'delete', profile: row})}>删除</button>
            </>}
            <button className="button secondary" disabled={disabled || (active && !row.pending)}
              onClick={() => run(() => api<Profiles>(path + '/' + row.id + '/apply','POST',{expected_revision: data.revision}), 'applied')}>
              {active && !row.pending ? '已应用' : '应用'}
            </button>
          </div>
        </li>;
      })}</ul>}
    </section>
    <p className="map-profiles-note"><ShieldCheck size={16}/>仅管理员可管理配置。列表隐藏 Key，已打开的地图页面请刷新后使用新配置。</p>
    {action?.kind === 'edit' && <ProfileEditor profile={action.profile} busy={busy} error={error} close={() => open()} save={save}/>}
    {action?.kind === 'delete' && <Modal title="删除地图配置" busy={busy} onClose={() => open()}>
      <p className="confirm-text map-profile-confirm">确认删除「{action.profile.name}」及其中保存的 Key？删除后无法恢复。</p>
      <ErrorMessage text={error}/>
      <div className="modal-actions">
        <button className="button secondary" disabled={busy} onClick={() => open()}>取消</button>
        <button className="button danger" disabled={busy} onClick={() => run(() => api<Profiles>(path + '/' + action.profile.id + '?expected_revision=' + data!.revision, 'DELETE'), 'deleted')}>确认删除</button>
      </div>
    </Modal>}
  </div>;
}

type EditorProps = {profile?: Profile; busy: boolean; error: string; close: () => void; save: (values: Changes) => void};

function ProfileEditor({profile, busy, error, close, save}: EditorProps) {
  const [name, setName] = useState(profile?.name ?? '');
  const [provider, setProvider] = useState<Provider>(profile?.provider ?? 'AMAP');
  const [web, setWeb] = useState('');
  const [js, setJS] = useState('');
  const [code, setCode] = useState('');
  const [invalid, setInvalid] = useState('');
  const retained = profile?.provider === provider ? profile : undefined;
  const dirty = name !== (profile?.name ?? '') || provider !== (profile?.provider ?? 'AMAP') || !!(web || js || code);
  const discard = () => confirmDiscard('放弃本次地图配置修改？未保存的 Key 将被清空。');
  useEffect(() => {
    if (!dirty && !busy) return;
    const unload = (event: BeforeUnloadEvent) => {event.preventDefault(); event.returnValue = '';};
    const leave = (event: Event) => (event as CustomEvent<Promise<boolean>[]>).detail.push(busy ? Promise.resolve(false) : discard());
    window.addEventListener('beforeunload', unload);
    window.addEventListener('suka-before-leave', leave);
    return () => {window.removeEventListener('beforeunload', unload); window.removeEventListener('suka-before-leave', leave);};
  }, [dirty, busy]);
  async function cancel() { if (!dirty || await discard()) close(); }
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const apply = (event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'apply';
    const changes: Changes = {name: name.trim(), provider, apply};
    if (!changes.name) return setInvalid('请输入配置名称。');
    if (provider !== 'OPEN') {
      if (provider === 'AMAP') {
        if (!!js.trim() !== !!code.trim()) return setInvalid('JS API Key 和安全密钥需要成对填写。');
        if (!web.trim() && !js.trim() && !retained?.has_web_key && !retained?.has_js_key)
          return setInvalid('请填写 Web 服务 Key，或填写 JS API Key 和安全密钥。');
        if (code.trim()) changes.security_code = code.trim();
      } else if (!js.trim() && !retained?.has_js_key) {
        return setInvalid('请填写' + labels[provider].js + '。');
      }
      if (web.trim()) changes.web_key = web.trim();
      if (js.trim()) changes.js_key = js.trim();
    }
    setInvalid('');
    save(changes);
  }
  function switchProvider(value: Provider) {
    setProvider(value);
    setWeb('');
    setJS('');
    setCode('');
  }
  const secretProps = {type: 'password', autoComplete: 'new-password', maxLength: 256, spellCheck: false} as const;
  return <Modal title={profile ? '编辑地图配置' : '新增地图配置'} busy={busy} onClose={cancel}>
    <form className="map-profile-form" onSubmit={submit} onChange={() => setInvalid('')} autoComplete="off">
      <fieldset disabled={busy}>
        <label htmlFor="profile-name">配置名称</label>
        <input id="profile-name" required maxLength={48} value={name} placeholder="例如 苏州仓备用" onChange={e => setName(e.target.value)}/>
        <label htmlFor="profile-provider">地图服务</label>
        <select id="profile-provider" value={provider} onChange={e => switchProvider(e.target.value as Provider)}>
          {Object.entries(providers).map(([id, label]) => <option key={id} value={id}>{label}</option>)}
        </select>
        {profile && !retained && profile.provider !== 'OPEN' && <p className="map-provider-warning">保存后将移除此配置原有的{providers[profile.provider]} Key。</p>}
        {provider === 'OPEN' ? <div className="map-open-hint">
          <p>开放地图无需 Key。地址搜索使用 Photon，行政区划和配送算路仍使用系统默认的高德 Web 服务。</p>
        </div> : <div key={provider}>
          {provider === 'AMAP' ? <p className="muted">{retained ? '留空保留原设置。' : '至少设置一组 Key。'}未设置的服务沿用系统默认配置。</p>
            : <p className="muted">浏览器端密钥用于显示地图。地址搜索、自动定位、普通驾车和货车算路均需此厂商的服务端密钥及相应权限。行政区划仍由高德提供。</p>}
          <label htmlFor="profile-js">{labels[provider].js}</label>
          <input {...secretProps} id="profile-js" value={js} placeholder={retained?.has_js_key ? '已设置，留空保留' : '用于浏览器地图显示和选点'} onChange={e => setJS(e.target.value)}/>
          {provider === 'AMAP' && <>
            <label htmlFor="profile-code">安全密钥</label>
            <input {...secretProps} id="profile-code" value={code} placeholder="与 JS API Key 配套的安全密钥" onChange={e => setCode(e.target.value)}/>
          </>}
          <label htmlFor="profile-web">{labels[provider].web}</label>
          <input {...secretProps} id="profile-web" value={web} placeholder={retained?.has_web_key ? '已设置，留空保留' : provider === 'AMAP' ? '用于地址搜索、行政区划和线路规划' : '可选，用于地址搜索、定位和算路'} onChange={e => setWeb(e.target.value)}/>
          <p className="muted">浏览器端 Key 会随地图加载。请在地图平台设置可用域名。</p>
        </div>}
      </fieldset>
      <ErrorMessage text={invalid || error}/>
      <div className="modal-actions">
        <button className="text-button" type="button" disabled={busy} onClick={cancel}>取消</button>
        <button className="button secondary" disabled={busy} type="submit">仅保存</button>
        <button className="button primary" disabled={busy} type="submit" value="apply">{busy && <Spinner/>}保存并应用</button>
      </div>
    </form>
  </Modal>;
}
