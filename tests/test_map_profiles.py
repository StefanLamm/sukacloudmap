from concurrent.futures import ThreadPoolExecutor
import json

from fastapi.testclient import TestClient
from pydantic import SecretStr
import pytest
from sqlalchemy import select

from app.main import create_app
from app.map_profiles import effective_settings, key_path
from app.models import AuditEvent, MapProfileStore
from conftest import create_member, login, USER_PASSWORD


URL = '/api/maps/profiles'


def save(client, rev=0, name='常用', **changes):
    data = {'expected_revision': rev, 'name': name, 'web_key': 'PRIVATE_WEB', 'provider': 'AMAP', **changes}
    response = client.post(URL, json=data)
    assert response.status_code == 201, response.text
    return response.json()


def test_access_and_csrf(client):
    assert client.get(URL).status_code == 401
    login(client)
    create_member(client)
    assert client.post(URL, headers={'X-CSRF-Token':'bad'}, json=dict(name='x', expected_revision=0, provider='OPEN')).status_code == 403
    assert client.post(URL, headers={'Origin':'https://example.invalid'}, json={}).status_code == 403
    item = save(client, apply=True)['items'][1]
    delete_path = '/' + item['id'] + '?expected_revision=1&replacement_id=default'
    assert client.delete(URL + delete_path, headers={'X-CSRF-Token': 'bad'}).status_code == 403
    login(client, 'member', USER_PASSWORD)
    payload = dict(name='非法', provider='OPEN', expected_revision=1)
    for method, path, body in [('GET', '', None), ('POST', '', payload), ('PATCH', '/' + item['id'], payload),
                               ('POST', '/default/apply', {'expected_revision': 1}),
                               ('DELETE', '/' + item['id'] + '?expected_revision=1', None),
                               ('DELETE', delete_path, None)]:
        assert client.request(method, URL+path, json=body).status_code == 403


def test_delete_active_with_pending_name_switches_once_and_keeps_replacement_keys(client, settings, app):
    login(client)
    first = save(client, apply=True)['active_id']
    other = save(client, 1, '备用', provider='BAIDU', js_key='PUBLIC_NEW', web_key='PRIVATE_NEW')['items'][2]['id']
    path = URL + '/' + first
    edit = client.patch(path, json=dict(name='改名', provider='AMAP', expected_revision=2)).json()
    assert edit['active_name'] == '常用' and edit['items'][1]['pending']
    with app.state.sessions() as db:
        assert effective_settings(settings, db).road_web_key.get_secret_value() == 'PRIVATE_WEB'

    response = client.delete(path, params=dict(expected_revision=3, replacement_id=other))
    assert response.status_code == 200
    result = response.json()
    assert result['revision'] == 4 and result['active_id'] == other and result['active_provider'] == 'BAIDU'
    assert [p['id'] for p in result['items']] == ['default', other]
    assert client.get('/api/maps/config').json()['js_key'] == 'PUBLIC_NEW'
    with app.state.sessions() as db:
        assert effective_settings(settings, db).road_web_key.get_secret_value() == 'PRIVATE_NEW'
        event = db.scalars(select(AuditEvent).where(AuditEvent.action == 'MAP_PROFILE_DELETED')).one()
        assert event.entity_id == first and '切换' in event.summary
        for value in ('PRIVATE_NEW', 'PUBLIC_NEW', 'PRIVATE_WEB'):
            assert value not in response.text + event.summary

    restored = client.delete(URL + '/' + other, params=dict(expected_revision=4, replacement_id='default')).json()
    assert restored['revision'] == 5 and restored['active_id'] == 'default' and len(restored['items']) == 1
    with app.state.sessions() as db:
        store = db.get(MapProfileStore, 1)
        assert store.active is None and store.profiles == []


def test_invalid_or_stale_replacement_never_removes_or_switches_profiles(client, app):
    login(client)
    first = save(client, apply=True)['active_id']
    saved = save(client, 1, '备用')
    other = saved['items'][2]['id']
    for target, replacement, status in [(first, first, 409), (first, 'missing', 404), (other, 'default', 409),
                                        ('default', other, 404)]:
        response = client.delete(URL + '/' + target, params=dict(expected_revision=2, replacement_id=replacement))
        assert response.status_code == status
        assert client.get(URL).json() == saved

    # A separate edit after the delete dialog was opened invalidates its selection.
    edited = client.patch(URL + '/' + other, json=dict(expected_revision=2, name='新备用', provider='AMAP')).json()
    assert client.delete(URL + '/' + first, params=dict(expected_revision=2, replacement_id=other)).status_code == 409
    assert client.get(URL).json() == edited
    with app.state.sessions() as db:
        store = db.get(MapProfileStore, 1)
        store.profiles = [store.profiles[0], {**store.profiles[1], 'sealed': 'corrupt'}]
        db.commit()
    assert client.delete(URL + '/' + first, params=dict(expected_revision=3, replacement_id=other)).status_code == 503
    assert client.get(URL).json() == edited
    with app.state.sessions() as db:
        assert effective_settings(app.state.settings, db).road_web_key.get_secret_value() == 'PRIVATE_WEB'
        assert not db.scalar(select(AuditEvent).where(AuditEvent.action == 'MAP_PROFILE_DELETED'))


def test_concurrent_edit_and_delete_of_active_profile_have_only_one_winner(client, app):
    login(client)
    first = save(client, apply=True)['active_id']
    path = URL + '/' + first
    with TestClient(app) as second, ThreadPoolExecutor(max_workers=2) as workers:
        login(second)
        edit = workers.submit(client.patch, path, json=dict(
            expected_revision=1, name='已改名', provider='AMAP', apply=True))
        delete = workers.submit(second.delete, path, params=dict(expected_revision=1, replacement_id='default'))
        responses = [edit.result(), delete.result()]
    assert sorted(r.status_code for r in responses) == [200, 409]
    result = client.get(URL).json()
    assert result['revision'] == 2 and result == next(r.json() for r in responses if r.status_code == 200)
    assert result['active_name'] == ('已改名' if edit.result().status_code == 200 else '系统默认')


def test_save_only_edit_switch_restart_and_delete(client, settings, app, tmp_path):
    login(client)
    settings.amap_js_key = SecretStr('SYSTEM_BROWSER')
    settings.amap_security_js_code = SecretStr('SYSTEM_SECRET')
    settings.amap_web_service_key = SecretStr('SYSTEM_WEB')
    csp = client.get('/api-keys').headers['content-security-policy']
    assert "script-src 'self';" in csp and 'https://' not in csp
    initial = client.get(URL).json()
    assert initial['revision'] == 0 and initial['active_id'] == 'default'
    saved = save(client)
    assert len(saved['items']) == 2 and saved['active_id'] == 'default'
    assert not saved['items'][1]['has_js_key'] and saved['items'][1]['js_ready']
    first = URL + '/' + saved['items'][1]['id']
    assert 'js_key' not in client.get('/api/maps/config').json()
    activated = client.post(first+'/apply', json={'expected_revision':1}).json()
    assert activated['active_name'] == '常用'
    assert client.get('/api/maps/config').json()['js_key'] == 'SYSTEM_BROWSER'
    assert client.delete(first+'?expected_revision=2').status_code == 409
    assert client.patch(first, json={'name':'旧编辑', 'expected_revision':1, 'provider':'OPEN'}).status_code == 409
    response = client.patch(first, json={'expected_revision':2, 'name':'备用', 'provider':'AMAP',
                                         'js_key':'PUBLIC_BROWSER', 'security_code':'PRIVATE_SECURITY'})
    assert response.json()['items'][1]['pending'] and response.json()['active_name'] == '常用'
    assert client.get('/api/maps/config').json()['js_key'] == 'SYSTEM_BROWSER'
    assert client.post(first+'/apply', json={'expected_revision':3}).json()['active_name'] == '备用'
    with app.state.sessions() as db:
        resolved = effective_settings(settings, db)
        assert resolved.amap_web_service_key.get_secret_value() == 'PRIVATE_WEB'
        assert resolved.amap_security_js_code.get_secret_value() == 'PRIVATE_SECURITY'
    save(client, 4, '备用二', js_key='PUBLIC_SECOND', security_code='PRIVATE_SECOND', web_key='WEB_SECOND', apply=True)
    listed = client.get(URL)
    assert listed.headers['cache-control'] == 'no-store'
    assert client.get('/api/maps/config').json()['js_key'] == 'PUBLIC_SECOND'
    with app.state.sessions() as db:
        events = list(db.scalars(select(AuditEvent.summary)))
        assert len([e for e in events if '地图接口' in e]) == 5
    material = key_path(settings)
    assert material.stat().st_mode & 0o777 == 0o600
    for unsafe in ('PRIVATE_WEB','PRIVATE_SECURITY','PRIVATE_SECOND','PUBLIC_SECOND','PUBLIC_BROWSER','WEB_SECOND'):
        assert unsafe not in listed.text + json.dumps(events)
        for file in tmp_path.glob('test.db*'):
            assert unsafe.encode() not in file.read_bytes()
    with TestClient(create_app(settings)) as fresh_client:
        login(fresh_client)
        assert fresh_client.get('/api/maps/config').json()['js_key'] == 'PUBLIC_SECOND'
        switch = fresh_client.post(first+'/apply', json={'expected_revision':5})
        assert switch.json()['active_name'] == '备用'
        assert fresh_client.get('/api/maps/config').json()['js_key'] == 'PUBLIC_BROWSER'
        assert fresh_client.post(URL+'/default/apply',json={'expected_revision':6}).json()['active_provider'] == 'OPEN'
        assert fresh_client.delete(first+'?expected_revision=7').status_code == 200
        assert fresh_client.post(first+'/apply', json={'expected_revision':8}).status_code == 404
        assert fresh_client.delete(URL+'/default?expected_revision=8').status_code == 404
    assert settings.map_provider == 'OPEN' and settings.amap_web_service_key.get_secret_value() == 'SYSTEM_WEB'


@pytest.mark.parametrize('update', [
    {'provider':'UNSUPPORTED'}, {'name':'   '}, {'name':'试'*49}, {'name':'PRIVATE_WEB'},
    {'provider':'AMAP', 'web_key':None}, {'provider':'TENCENT'}, {'provider':'OPEN'},
    {'js_key':'PUBLIC_ONLY'}, {'security_code':'PRIVATE_ONLY'},
    {'provider':'BAIDU','js_key':'PRIVATE_WEB'}, {'web_key':'not a key'},
    {'web_key':'k'*257}, {'provider':'TENCENT','js_key':'PUBLIC','security_code':'PRIVATE'},
    {'web_url':'https://example.org'},
])
def test_invalid_drafts_never_become_active(client, update):
    login(client)
    response = client.post(URL, json={'name':'无效', 'web_key':'PRIVATE_WEB', 'provider':'AMAP',
                                      'expected_revision':0,'apply':True, **update})
    assert response.status_code == 422 and 'PRIVATE_WEB' not in response.text
    assert client.get(URL).json()['revision'] == 0


def test_duplicate_name_and_no_cross_vendor_credentials(client, app):
    login(client)
    first = save(client, name='SZ 专线', js_key='PUBLIC_MAP', security_code='PRIVATE_SECURITY', apply=True)
    assert client.post(URL,json=dict(name='  ｓｚ 专线 ',provider='OPEN',expected_revision=1)).status_code == 409
    path = URL + '/' + first['active_id']
    assert client.patch(path,json=dict(name='SZ 专线',provider='BAIDU',expected_revision=1)).status_code == 422
    response = client.patch(path,json=dict(name='SZ 专线',provider='BAIDU',expected_revision=1,js_key='PUBLIC_NEW',apply=True))
    assert response.status_code == 200 and not response.json()['items'][1]['web_ready']
    with app.state.sessions() as db:
        settings = effective_settings(app.state.settings, db)
        assert settings.road_web_key is None and settings.map_js_key.get_secret_value() == 'PUBLIC_NEW'
    assert client.get('/api/maps/search?q=南京').status_code == 503


def test_encrypted_state_fails_closed_but_admin_can_recover(client, settings, app):
    login(client)
    saved = save(client, apply=True)
    path = key_path(settings)
    path.rename(path.with_suffix('.held'))
    assert client.get('/api/maps/config').status_code == 503
    assert client.get(URL).status_code == 200 and client.get('/api-keys').status_code == 200
    assert client.post(URL+'/default/apply',json={'expected_revision':1}).status_code == 200
    assert client.get('/api/maps/config').status_code == 200
    response = client.post(URL,json=dict(name='新',provider='AMAP',web_key='OTHER',expected_revision=2))
    assert response.status_code == 503 and not path.exists()
    path.with_suffix('.held').rename(path)
    path.chmod(0o644)
    apply = URL + '/' + saved['active_id'] + '/apply'
    assert client.post(apply,json={'expected_revision':2}).status_code == 503
    path.chmod(0o600)
    with app.state.sessions() as db:
        row = db.get(MapProfileStore,1)
        row.profiles = [{**row.profiles[0], 'sealed':'bad-token'}]
        db.commit()
    assert client.post(apply,json={'expected_revision':2}).status_code == 503
    assert client.get(URL).json()['active_id'] == 'default'


@pytest.mark.parametrize('provider', ['AMAP', 'BAIDU', 'TENCENT'])
def test_default_public_key_cannot_expose_a_server_secret(client, settings, provider):
    login(client)
    settings.map_provider = provider
    if provider == 'AMAP':
        settings.amap_js_key = settings.amap_web_service_key = SecretStr('PRIVATE_SERVER')
        settings.amap_security_js_code = SecretStr('SECURITY')
    else:
        settings.map_js_key = settings.map_web_key = SecretStr('PRIVATE_SERVER')
    response = client.get('/api/maps/config')
    assert response.status_code == 422 and 'PRIVATE_SERVER' not in response.text
    assert client.get(URL).status_code == 200
    save(client, name='恢复开放地图', provider='OPEN', web_key=None, apply=True)
    assert client.get('/api/maps/config').json()['crs'] == 'WGS84'
