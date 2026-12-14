"""Baidu and Tencent search, using only the selected provider's server credential."""
from collections import OrderedDict
from threading import Lock
from time import monotonic

import httpx

from app.amap_limits import AMapRateLimiter, RateLimitWaitError
from app.amap_service import point, secret, text_value
from app.api import ApiError


class VendorSearchService:
    def __init__(self, settings, *, transport=None, clock=monotonic):
        self.provider = settings.map_provider
        self.name = {'BAIDU': '百度地图', 'TENCENT': '腾讯地图'}[self.provider]
        self.key = secret(settings.map_web_key)
        self.transport, self.clock = transport, clock
        self.limiter = AMapRateLimiter.from_settings(settings)
        self.cache = OrderedDict()
        self.lock = Lock()

    def search(self, query):
        query = ' '.join(query.split())
        if not 2 <= len(query) <= 200:
            raise ApiError(422, 'MAP_QUERY_INVALID', '请输入2至200字的城市、地址或地点名称。')
        if not self.key:
            raise ApiError(503, 'MAP_KEY_MISSING', f'请在 API接口 中配置{self.name}的 Web 服务 Key。')
        with self.lock:
            if query in self.cache and self.cache[query][0] > self.clock():
                self.cache.move_to_end(query)
                return self.cache[query][1]
            result = self._lookup(query)
            self.cache[query] = self.clock() + 600, result
            if len(self.cache) > 256:
                self.cache.popitem(last=False)
            return result

    def _lookup(self, query):
        baidu = self.provider == 'BAIDU'
        if baidu:
            endpoint = 'https://api.map.baidu.com/place/v2/suggestion'
            params = dict(ak=self.key, query=query, region='全国', city_limit='false', output='json')
        else:
            endpoint = 'https://apis.map.qq.com/ws/place/v1/suggestion'
            params = dict(key=self.key, keyword=query, region_fix=0, page_size=5, output='json')
        try:
            self.limiter.acquire('poi_search')
            with httpx.Client(transport=self.transport, timeout=10, follow_redirects=False) as client:
                response = client.get(endpoint, params=params)
                if response.status_code == 429:
                    raise ApiError(429, 'MAP_SEARCH_RATE_LIMIT', f'{self.name}检索请求较多，请稍后重试。')
                response.raise_for_status()
                if len(response.content) > 2 * 1024 * 1024:
                    raise ValueError()
                payload = response.json()
            if str(payload['status']) != '0':
                raise ApiError(502, 'MAP_SEARCH_REJECTED', f'{self.name}检索未通过，请核对 Web 服务 Key、权限和配额。')
            # Check decoded data too, including escaped strings in JSON responses.
            if self.key in str(payload):
                raise ValueError()
            rows = payload['result' if baidu else 'data']
            if not isinstance(rows, list):
                raise ValueError()
            items = []
            for row in rows:
                location = row.get('location') or {}
                position = point(f"{location.get('lng')},{location.get('lat')}")
                if not position or (position['longitude'], position['latitude']) == ('0', '0'):
                    continue
                title = text_value(row.get('name' if baidu else 'title'))
                parts = {key: text_value(row.get(field))[:120] for key, field in
                         (('state', 'province'), ('city', 'city'), ('district', 'district'))}
                address = text_value(row.get('address')) or ''.join(dict.fromkeys(parts.values())) + title
                if not title:
                    continue
                items.append({**position, 'name': title[:120], 'address': address[:300], 'address_parts': parts,
                              'provider': self.provider, 'crs': 'BD09' if baidu else 'GCJ02',
                              'location_source': self.name + '地点搜索',
                              'automatic_scope_ok': str(row.get('type', 0)) != '4'})
                if len(items) == 5:
                    break
            return {'provider': self.name, 'items': items}
        except RateLimitWaitError:
            raise ApiError(429, 'MAP_SEARCH_RATE_WAIT', '地点搜索正在排队，请稍后重试。') from None
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            raise ApiError(502, 'MAP_SEARCH_UNAVAILABLE', f'{self.name}地点搜索暂时不可用，请稍后重试。') from None
