"""Workspace-wide saved map profiles. The applied snapshot changes only on Apply."""
import json
import os
from pathlib import Path
import stat

from cryptography.fernet import Fernet, InvalidToken
from pydantic import SecretStr
from sqlalchemy.engine import make_url

from app.amap_service import secret
from app.api import ApiError
from app.config import ROOT
from app.models import MapProfileStore


def key_path(settings):
    url = make_url(settings.database_url.get_secret_value())
    if url.get_backend_name() == 'sqlite' and url.database not in (None, '', ':memory:'):
        path = Path(url.database).resolve()
        return path.with_name(path.name + '.map-key')
    return ROOT / 'data' / 'workspace.map-key'


def _unavailable():
    return ApiError(503, 'MAP_KEY_UNAVAILABLE', '地图密钥文件不可用或配置已损坏，请恢复密钥备份或应用系统默认配置。')


def _cipher(settings, *, create=False):
    """Writers already hold the database write lock. Never replace a missing key for existing data."""
    path = key_path(settings)
    try:
        if create:
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            try:
                fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                with os.fdopen(fd, 'wb') as stream:
                    stream.write(Fernet.generate_key())
                    stream.flush()
                    os.fsync(stream.fileno())
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as stream:
            meta = os.fstat(stream.fileno())
            if (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1 or meta.st_mode & 0o077
                    or meta.st_uid != os.geteuid() or meta.st_size != 44):
                raise _unavailable()
            return Fernet(stream.read(45))
    except (OSError, ValueError):
        raise _unavailable() from None


def seal(settings, profile, credentials, *, create):
    body = json.dumps([profile['id'], profile['provider'], credentials], separators=(',', ':'))
    return _cipher(settings, create=create).encrypt(body.encode()).decode('ascii')


def unseal(settings, profile):
    if profile['provider'] == 'OPEN':
        return {}
    try:
        profile_id, provider, credentials = json.loads(_cipher(settings).decrypt(profile['sealed']))
        if profile_id != profile['id'] or provider != profile['provider'] or not isinstance(credentials, dict):
            raise _unavailable()
        return credentials
    except (InvalidToken, ValueError, KeyError, TypeError):
        raise _unavailable() from None


def effective_provider(settings, db):
    store = db.get(MapProfileStore, 1)
    return store.active['provider'] if store and store.active else settings.map_provider


def resolve(settings, profile):
    if not profile:
        return settings
    values = unseal(settings, profile)
    provider = profile['provider']
    update = {'map_provider': provider, 'map_js_key': None, 'map_web_key': None}
    if provider == 'AMAP':
        for source, target in [('web_key', 'amap_web_service_key'), ('js_key', 'amap_js_key'),
                               ('security_code', 'amap_security_js_code')]:
            if values.get(source):
                update[target] = SecretStr(values[source])
    elif provider in ('BAIDU', 'TENCENT'):
        update['map_js_key'] = SecretStr(values['js_key'])
        if values.get('web_key'):
            update['map_web_key'] = SecretStr(values['web_key'])
    result = settings.model_copy(update=update)
    check_public_key(result, settings)
    return result


def check_public_key(result, settings):
    public_key = secret(result.amap_js_key if result.map_provider == 'AMAP' else result.map_js_key)
    if public_key and public_key in {secret(k) for k in (
        result.amap_web_service_key, result.amap_security_js_code, result.map_web_key,
        settings.amap_web_service_key, settings.amap_security_js_code, settings.map_web_key
    )}:
        raise ApiError(422, 'MAP_KEY_REUSE', '浏览器 Key 不能与服务端 Key 或安全密钥相同。')


def effective_settings(settings, db):
    store = db.get(MapProfileStore, 1)
    return resolve(settings, store.active if store else None)


def describe(settings, store):
    """List safe metadata even if a key backup needs restoring."""
    default = dict(id='default', name='系统默认', provider=settings.map_provider,
                   has_web_key=False, has_js_key=False)
    current = store.active or default

    def describe_one(profile):
        provider = profile['provider']
        web = profile['has_web_key']
        js = profile['has_js_key']
        if provider in ('AMAP', 'OPEN'):
            web = web or bool(secret(settings.amap_web_service_key))
            js = provider == 'AMAP' and (js or bool(secret(settings.amap_js_key) and secret(settings.amap_security_js_code)))
        elif profile['id'] == 'default':
            web, js = bool(secret(settings.map_web_key)), bool(secret(settings.map_js_key))
        return {**{k: profile[k] for k in ('id', 'name', 'provider', 'has_web_key', 'has_js_key')},
                'web_ready': web, 'js_ready': js, 'pending': current['id'] == profile['id'] and current != profile}

    return dict(revision=store.revision, active_id=current['id'], active_name=current['name'],
                active_provider=current['provider'], items=[describe_one(p) for p in [default, *store.profiles]])
