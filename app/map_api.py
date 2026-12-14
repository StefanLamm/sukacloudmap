from typing import Literal

from fastapi import APIRouter, Depends, Query, Request, Response

from app.api import ApiError, Identity, authenticated, database
from app.map_profiles import check_public_key, effective_settings
from app.amap_service import secret, security_proxy

router = APIRouter(prefix='/api/maps')
proxy_router = APIRouter()


@router.get('/config')
def map_config(request: Request, identity: Identity = Depends(authenticated), db=Depends(database)):
    s = effective_settings(request.app.state.settings, db)
    request.state.map_provider = s.map_provider
    if s.map_provider == 'OPEN':
        return {'tile_url': s.map_tile_url, 'attribution': '© OpenStreetMap contributors', 'crs': 'WGS84'}
    check_public_key(s, request.app.state.settings)
    if s.map_provider in {'BAIDU', 'TENCENT'}:
        baidu = s.map_provider == 'BAIDU'
        public = secret(s.map_js_key)
        return {'provider': s.map_provider, 'crs': 'BD09' if baidu else 'GCJ02',
                'attribution': '© 百度地图' if baidu else '© 腾讯地图',
                'js_ready': bool(public), 'js_key': public or None,
                'geocoder_ready': bool(secret(s.map_web_key))}
    js_ready = bool(secret(s.amap_js_key) and secret(s.amap_security_js_code))
    return {'provider': 'AMAP', 'crs': 'GCJ02', 'attribution': '© 高德地图',
            'js_ready': js_ready, 'geocoder_ready': bool(secret(s.amap_web_service_key)),
            'js_key': secret(s.amap_js_key) if js_ready else None, 'security_proxy': '/_AMapService'}


@proxy_router.get('/_AMapService/{path:path}')
def amap_security_proxy(path: str, request: Request, identity: Identity = Depends(authenticated), db=Depends(database)):
    settings = effective_settings(request.app.state.settings, db)
    if settings.map_provider != 'AMAP':
        raise ApiError(404, 'AMAP_DISABLED', '当前未使用高德底图，请刷新页面。')
    content, content_type = security_proxy(settings, path, list(request.query_params.multi_items()),
                                           transport=getattr(request.app.state, 'map_proxy_transport', None))
    return Response(content=content, headers={'Content-Type': content_type})


@router.get('/search')
def search_places(request: Request, q: str = Query(min_length=2, max_length=200),
                  provider: Literal['AMAP', 'OPEN', 'BAIDU', 'TENCENT'] | None = None,
                  identity: Identity = Depends(authenticated), db=Depends(database)):
    return request.app.state.map_search.search(q, db=db, provider=provider)
