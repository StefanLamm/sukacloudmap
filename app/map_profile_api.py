"""Administrator-only map configuration. No endpoint returns stored credentials."""
import re
import unicodedata
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictBool, field_validator
from sqlalchemy.orm import Session

from app.api import ApiError, Identity, admin, database, event, stale
from app.map_profiles import describe, resolve, seal, unseal
from app.models import MapProfileStore, new_id

router = APIRouter(prefix='/api/maps/profiles')


class Revision(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)
    expected_revision: int = Field(strict=True, ge=0)


class ProfileInput(Revision):
    name: str
    provider: Literal['AMAP', 'OPEN', 'BAIDU', 'TENCENT']
    web_key: SecretStr | None = None
    js_key: SecretStr | None = None
    security_code: SecretStr | None = None
    apply: StrictBool = False

    @field_validator('name')
    @classmethod
    def validate_name(cls, value):
        value = unicodedata.normalize('NFKC', value.strip())
        if not 1 <= len(value) <= 48 or any(unicodedata.category(c).startswith('C') for c in value):
            raise ValueError('配置名称无效')
        return value

    @field_validator('web_key', 'js_key', 'security_code')
    @classmethod
    def validate_key(cls, value):
        if value is None:
            return None
        raw = value.get_secret_value().strip()
        if not re.fullmatch(r'[A-Za-z0-9._~-]{1,256}', raw):
            raise ValueError('密钥格式无效')
        return SecretStr(raw)


def read_store(db):
    return db.get(MapProfileStore, 1) or MapProfileStore(id=1, revision=0, profiles=[])


def find_profile(store, profile_id):
    for item in store.profiles:
        if item['id'] == profile_id:
            return item
    raise ApiError(404, 'MAP_PROFILE_MISSING', '地图配置不存在，请刷新后重试。')


def set_active(settings, store, profile_id):
    profile = None if profile_id == 'default' else find_profile(store, profile_id)
    resolve(settings, profile)
    store.active = profile


def persist(request, db, identity, store, action, profile_id, summary):
    store.revision += 1
    db.add(store)
    event(db, identity.account.id, action, profile_id, summary)
    result = describe(request.app.state.settings, store)
    db.commit()
    return result


@router.get('')
def list_profiles(request: Request, identity: Identity = Depends(admin), db: Session = Depends(database)):
    return describe(request.app.state.settings, read_store(db))


def save(request, db, identity, payload, profile_id=None):
    settings = request.app.state.settings
    store = read_store(db)
    stale(store, payload.expected_revision)
    old = find_profile(store, profile_id) if profile_id else None
    if payload.name == '系统默认' or any(item['id'] != profile_id and item['name'].casefold() == payload.name.casefold()
                                       for item in store.profiles):
        raise ApiError(409, 'MAP_NAME_USED', '配置名称已使用，请更换名称。')
    provider = payload.provider
    entered = {k: value.get_secret_value() for k in ('web_key', 'js_key', 'security_code')
               if (value := getattr(payload, k)) is not None}
    if provider == 'OPEN' and entered or provider != 'AMAP' and 'security_code' in entered:
        raise ApiError(422, 'MAP_KEY_UNEXPECTED', '当前地图服务不使用这些密钥，请检查配置。')
    if provider == 'AMAP' and ('js_key' in entered) != ('security_code' in entered):
        raise ApiError(422, 'MAP_JS_PAIR_REQUIRED', '高德 JS API Key 和安全密钥需要一起填写。')
    credentials = unseal(settings, old) if old and provider == old['provider'] else {}
    credentials.update(entered)
    if provider == 'AMAP' and not credentials:
        raise ApiError(422, 'MAP_KEY_REQUIRED', '请填写高德 Web 服务 Key 或完整的 JS API Key 和安全密钥。')
    if provider in ('BAIDU', 'TENCENT') and not credentials.get('js_key'):
        raise ApiError(422, 'MAP_JS_REQUIRED', '请填写所选地图服务的浏览器端 Key。')
    if any(key in payload.name for key in credentials.values()):
        raise ApiError(422, 'MAP_NAME_SECRET', '请勿在配置名称中包含密钥。')
    item = dict(id=profile_id or new_id(), provider=provider, name=payload.name,
                has_web_key='web_key' in credentials, has_js_key='js_key' in credentials)
    if credentials:
        existing = [*store.profiles, store.active or {}]
        if old and not entered and old['provider'] == provider:
            item['sealed'] = old['sealed']
        else:
            item['sealed'] = seal(settings, item, credentials, create=not any(p.get('sealed') for p in existing))
    resolve(settings, item)
    store.profiles = [item if p['id'] == profile_id else p for p in store.profiles] if old else [*store.profiles, item]
    if payload.apply:
        store.active = item
    return persist(request, db, identity, store, 'MAP_PROFILE_SAVED', item['id'],
                   ('修改' if old else '新增') + '地图接口配置' + ('并应用' if payload.apply else ''))


@router.post('', status_code=201)
def create_profile(payload: ProfileInput, request: Request, identity: Identity = Depends(admin),
                   db: Session = Depends(database)):
    return save(request, db, identity, payload)


@router.patch('/{profile_id}')
def update_profile(profile_id: str, payload: ProfileInput, request: Request,
                   identity: Identity = Depends(admin), db: Session = Depends(database)):
    return save(request, db, identity, payload, profile_id)


@router.post('/{profile_id}/apply')
def apply_profile(profile_id: str, payload: Revision, request: Request, identity: Identity = Depends(admin),
                  db: Session = Depends(database)):
    store = read_store(db)
    stale(store, payload.expected_revision)
    set_active(request.app.state.settings, store, profile_id)
    return persist(request, db, identity, store, 'MAP_PROFILE_APPLIED', profile_id,
                   '恢复系统默认地图接口' if not store.active else '应用已保存的地图接口配置')


@router.delete('/{profile_id}')
def delete_profile(profile_id: str, request: Request, expected_revision: int = Query(ge=0),
                   replacement_id: str | None = Query(default=None, min_length=1, max_length=36),
                   identity: Identity = Depends(admin), db: Session = Depends(database)):
    store = read_store(db)
    stale(store, expected_revision)
    find_profile(store, profile_id)
    summary = '删除地图接口配置'
    if store.active and store.active['id'] == profile_id:
        if replacement_id is None or replacement_id == profile_id:
            raise ApiError(409, 'MAP_PROFILE_ACTIVE', '请为当前使用的配置选择另一条配置后再删除。')
        # Validate and switch under the same revision and write lock as deletion.
        set_active(request.app.state.settings, store, replacement_id)
        summary += '并切换至' + ('其他已保存配置' if store.active else '系统默认配置')
    elif replacement_id is not None:
        raise ApiError(409, 'MAP_PROFILE_NOT_ACTIVE', '此配置未在使用，无需切换。请刷新后重试。')
    store.profiles = [item for item in store.profiles if item['id'] != profile_id]
    return persist(request, db, identity, store, 'MAP_PROFILE_DELETED', profile_id, summary)
