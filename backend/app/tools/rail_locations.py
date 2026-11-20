"""铁路城市参数适配：行政身份经地图确认后转换，不改变用户出行范围。"""
from datetime import datetime
import re
from time import monotonic

from app.errors import ToolError
from app.tools.amap import AmapClient

SOURCE = 'https://lbs.amap.com/api/webservice/guide/api/district'
_CACHE = {}


class RailLocationResolver:
    def __init__(self, settings, *, client=None, cache=None):
        self.settings, self.client = settings, client
        self.cache = _CACHE if cache is None else cache

    def resolve(self, query):
        name = query.strip()
        # 非城市全称保持原值；县级市仍保留自身行政身份，不选择父城市。
        if not name.endswith('市'):
            return name, None
        cached = self.cache.get(name)
        if cached and cached[0] > monotonic():
            return cached[1], dict(cached[2])
        if self.client is None and not self.settings.amap_api_key:
            raise ToolError('rail_location_unavailable', '铁路城市全称需要行政地点核验，但地图服务尚未配置')
        from app.storage.public_cache import public_cache
        client = self.client or AmapClient(self.settings.amap_api_key, timeout=4, public_cache=public_cache(self.settings))
        data = client._request('/config/district', {'keywords': name, 'subdistrict': '0', 'extensions': 'base'})
        rows = data.get('districts')
        if not isinstance(rows, list):
            raise ToolError('rail_location_invalid_response', '行政地点服务未返回有效城市资料')
        found = {}
        for row in rows:
            if not isinstance(row, dict) or row.get('name') != name:
                continue
            code = str(row.get('adcode', ''))
            if not re.fullmatch(r'\d{6}', code) or row.get('level') not in {'city', 'province', 'district'}:
                continue
            found[code] = row
        if len(found) != 1:
            raise ToolError('rail_location_ambiguous' if found else 'rail_location_not_found',
                            '无法唯一确认铁路城市身份，请明确城市及省份；不会自动替换为其他城市')
        row = next(iter(found.values()))
        result = name[:-1]
        cache_info=getattr(client,'last_cache_info',None)
        info = {'query': query, 'name': name, 'supplier_name': result, 'adcode': str(row['adcode']),
                'level': row['level'], 'source_url': SOURCE,
                'retrieved_at': cache_info['fetched_at'] if cache_info else datetime.now().isoformat(timespec='seconds')}
        if len(self.cache) >= 512:
            self.cache.pop(next(iter(self.cache)))
        ttl=86400
        if cache_info:
            deadline=datetime.fromisoformat(cache_info['expires_at'])
            ttl=max(0,min(ttl,(deadline-datetime.now(deadline.tzinfo)).total_seconds()))
        self.cache[name] = monotonic() + ttl, result, info
        return result, dict(info)
