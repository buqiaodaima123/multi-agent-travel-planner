"""全国地点与铁路设施目录。公共目录不是班次/余票，也不表示设施正在运营。"""
from dataclasses import dataclass
from math import atan2, cos, radians, sin, sqrt
import re
from time import monotonic

import httpx

from app.errors import ToolError
from app.tools.amap import AmapClient
from app.tools.execution import check_execution, remaining_timeout

STATIONS_URL = 'https://kyfw.12306.cn/otn/resources/js/framework/station_name.js'
ADMIN_SOURCE = 'https://lbs.amap.com/api/webservice/guide/api/district'
_CACHE = {}


@dataclass(frozen=True)
class Location:
    id: str
    name: str
    kind: str
    code: str = ''
    parent_id: str = ''
    province: str = ''
    city: str = ''
    lat: float | None = None
    lon: float | None = None
    source: str = ''

    @property
    def query_name(self):
        return self.name.removesuffix('市')

    def public(self):
        from dataclasses import asdict
        return asdict(self)


def distance(a, b):
    if None in (a.lat,a.lon,b.lat,b.lon):
        return None
    x,y=radians(b.lat-a.lat),radians(b.lon-a.lon)
    h=sin(x/2)**2+cos(radians(a.lat))*cos(radians(b.lat))*sin(y/2)**2
    return 6371*2*atan2(sqrt(h),sqrt(max(0,1-h)))


def parse_admin(data):
    """只解析行政区接口的明确层级与坐标，不从名称猜行政码。"""
    result={}
    def walk(rows,parent='',province='',city='',depth=0):
        if not isinstance(rows,list) or depth>4:
            raise ToolError('location_catalog_contract_invalid','行政目录结构不符合契约')
        for row in rows:
            if not isinstance(row,dict):
                raise ToolError('location_catalog_contract_invalid','行政目录记录不符合契约')
            name,code,level=row.get('name'),str(row.get('adcode','')),row.get('level')
            if not isinstance(name,str) or not re.fullmatch(r'\d{6}',code):
                raise ToolError('location_catalog_contract_invalid','行政目录缺少地点身份')
            identity='amap:'+code
            local_province=name if level=='province' else province
            local_city=name if level=='city' and name not in {'市辖区','县'} else city
            if level=='province' and name.endswith('市'):
                local_city=name
            center=str(row.get('center','')).split(',')
            lat=lon=None
            if len(center)==2:
                try:
                    lon,lat=map(float,center)
                    if not (-90<=lat<=90 and -180<=lon<=180):lat=lon=None
                except ValueError:pass
            if level in {'province','city','district'} and name not in {'市辖区','县'}:
                node=Location(identity,name,level,code,parent,local_province,local_city,lat,lon,ADMIN_SOURCE)
                if identity in result and result[identity]!=node:
                    raise ToolError('location_catalog_conflict','行政目录包含冲突身份')
                result[identity]=node
                if len(result)>10000:
                    raise ToolError('location_catalog_limit','行政目录超过处理上限')
            walk(row.get('districts',[]),identity,local_province,local_city,depth+1)
    walk(data.get('districts'))
    return list(result.values())


def parse_stations(text):
    """解析官方静态站点目录的已核对字段，不执行远端 JavaScript。"""
    match=re.fullmatch(r"\s*var station_names\s*=\s*'([^']*)';\s*",text)
    if not match:
        raise ToolError('station_catalog_contract_invalid','铁路目录格式不可识别，未执行远端脚本')
    result={}
    for raw in match[1].split('@'):
        if not raw:continue
        fields=raw.split('|')
        if len(fields)!=11 or not fields[1] or not re.fullmatch(r'[A-Z]{3}',fields[2]):
            raise ToolError('station_catalog_contract_invalid','铁路站点目录字段不符合已核对契约')
        node=Location('12306:'+fields[2],fields[1],'station',fields[2],city=fields[7],source=STATIONS_URL)
        if node.id in result and result[node.id]!=node:
            raise ToolError('station_catalog_conflict','铁路目录出现站码冲突')
        result[node.id]=node
        if len(result)>20000:raise ToolError('station_catalog_limit','铁路目录超过处理上限')
    return list(result.values())


def canonical_station_name(query,*,catalog=None):
    """只有官方目录确认的铁路设施才扩展为地图车站查询；站码与航空码分开。"""
    name=query.strip()
    rows=(catalog or NationalLocations(None)).stations()
    candidates=[node for node in rows if name in {node.name,node.name+'站',node.name+'火车站',node.code}]
    if len(candidates)!=1:
        raise ToolError('rail_station_identity_unverified','铁路站点身份未能唯一确认，未按普通城市地址定位')
    return candidates[0].name+'站'


class NationalLocations:
    def __init__(self, settings, *, client=None, transport=None, cache=None):
        self.settings,self.client,self.transport=settings,client,transport
        self.cache=_CACHE if cache is None else cache

    def _cached(self,key,query):
        check_execution()
        cached=self.cache.get(key)
        if cached and cached[0]>monotonic():return cached[1]
        result=query()
        check_execution()
        self.cache[key]=(monotonic()+86400,result)
        return result

    def cities(self):
        def query():
            client=self.client or AmapClient(self.settings.amap_api_key,timeout=8)
            return parse_admin(client._request('/config/district',{'keywords':'中国','subdistrict':'3','extensions':'base'}))
        return self._cached('admin_v1',query)

    def stations(self):
        def query():
            from app.workflow.telemetry import external_call
            try:
                with external_call("rail_catalog","download"):
                    with httpx.Client(timeout=remaining_timeout(8),trust_env=False,follow_redirects=False,transport=self.transport) as client:
                        with client.stream('GET',STATIONS_URL) as response:
                            response.raise_for_status()
                            chunks=[];size=0
                            for chunk in response.iter_bytes():
                                check_execution();size+=len(chunk)
                                if size>2*1024*1024:raise ToolError('station_catalog_limit','铁路站点目录超过读取上限')
                                chunks.append(chunk)
                    return parse_stations(b''.join(chunks).decode('utf-8-sig'))
            except (httpx.HTTPError,UnicodeError):
                raise ToolError('station_catalog_unavailable','铁路公共站点目录暂不可用，不能据此判断没有车站') from None
        return self._cached('stations_20261102',query)

    def resolve_city(self,query):
        value=query.strip()
        cities=self.cities()
        def variants(node):
            return {node.name,node.query_name,node.province+node.name,node.province+node.query_name,
                    node.city+node.name,node.city.removesuffix('市')+node.name,
                    node.province+node.city+node.name}
        found=[n for n in cities if n.kind in {'city','district'} or (n.kind=='province' and n.name.endswith('市'))]
        found=[n for n in found if value in variants(n)]
        exact=[n for n in found if n.name==value]
        if exact:found=exact
        if len(found)!=1:
            raise ToolError('location_ambiguous' if found else 'location_not_found',
                '地点身份不唯一，请补充省份或明确城市/县区' if found else '未能确认城市/县区身份，需补充地点信息',
                details={'candidates':[n.public() for n in found[:12]]})
        return found[0]

    def hubs(self,origin,target,*,limit=3,allowed=None):
        """按全国目录生成有出处的枢纽候选；空间近似只用于搜索排序。"""
        candidates=[n for n in self.cities() if (n.kind=='city' or n.name.endswith('市'))
                    and n.id not in {origin.id,target.id} and None not in (n.lat,n.lon)
                    and not (n.province.endswith('市') and n.kind=='city')
                    and n.query_name not in {origin.query_name,target.query_name}]
        if allowed:
            candidates=list({n.id:n for n in (self.resolve_city(name) for name in allowed)
                             if n.id not in {origin.id,target.id} and None not in (n.lat,n.lon)}.values())
        direct=distance(origin,target)
        if direct is None:return []
        counts={}
        try:
            for station in self.stations():counts[station.city]=counts.get(station.city,0)+1
        except ToolError:
            pass  # 目录失联不等于没有车站，查询覆盖状态由搜索器报告。
        scores=[]
        for node in candidates:
            left,right=distance(origin,node),distance(node,target)
            if left is None or right is None:continue
            if not allowed and min(left,right)>max(600,direct*.65):continue
            penalty=500/(counts.get(node.query_name,0)+1)
            scores.append((left+right-direct+penalty,node,min(left,right)+penalty))
        # 同时保留两端接入点和途中枢纽，不按城市名称维护特例名单。
        ordered=[]
        for key in (lambda x:distance(origin,x[1])+500/(counts.get(x[1].query_name,0)+1),
                    lambda x:distance(target,x[1])+500/(counts.get(x[1].query_name,0)+1),lambda x:x[0]):
            for _,node,_ in sorted(scores,key=key):
                if node.id not in {n.id for n in ordered}:
                    ordered.append(node);break
        ordered += [node for _,node,_ in sorted(scores,key=lambda x:(x[0],x[2])) if node.id not in {n.id for n in ordered}]
        return ordered[:limit]
