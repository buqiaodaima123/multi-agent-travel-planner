"""无机场/车站城市的异地枢纽接入，独立保留地面路线与估算费用。"""
from datetime import timedelta
from math import ceil
import re

from app.domain.models import Evidence, FactType, GeoPoint, SurfaceConnector, now_local
from app.errors import ToolError
from app.tools.amap import AmapClient
from app.tools.aviation_locations import AviationLocationResolver
from app.tools.national_locations import distance


def ground_access_excluded(req):
    return any(text in (req.notes+' '+req.additional_requirements) for text in
        ('不打车','不要打车','不坐出租车','不坐网约车','禁止打车','全程只坐公交'))


def station_identity(client,name,city,mode=None):
    # IATA 码不能直接当普通地址交给地理编码；测试地图不额外访问外部服务。
    if isinstance(client,AmapClient) and mode=='train':
        from app.tools.national_locations import canonical_station_name
        return canonical_station_name(name)
    if isinstance(client,AmapClient) and re.fullmatch(r'[A-Z]{3}',name):
        airport=AviationLocationResolver().resolve(name,required_kind='airport')
        return airport.name
    return name


class SurfaceAccess:
    def __init__(self,settings,*,runtime=None,client=None):
        self.settings,self.runtime=settings,runtime
        self.client=client

    def __call__(self,req,node,hub,offers,side):
        if ground_access_excluded(req):
            raise ToolError('surface_access_excluded','用户明确排除了当前可查的出租车接入方式')
        estimate=distance(node,hub)
        if estimate is None or estimate>self.settings.transport_access_max_km:
            raise ToolError('surface_access_outside_search_range','异地枢纽超出本次地面接入搜索范围')
        return self._routes(req,node,hub,offers,side)

    def refresh(self,req,connector,offers):
        from app.tools.national_locations import Location
        node=Location('',connector.requested_city,'city',lat=connector.point.lat,lon=connector.point.lon)
        hub=Location('',connector.via_city,'city')
        matched=[o for o in offers if (o.from_station if connector.side=='origin' else o.to_station)==connector.station]
        if not matched:raise ToolError('surface_access_changed','原异地枢纽班次无法确认')
        return self._routes(req,node,hub,matched,connector.side)

    def _routes(self,req,node,hub,offers,side):
        if ground_access_excluded(req):
            raise ToolError('surface_access_excluded','用户明确排除了当前可查的出租车接入方式')
        client=self.client or AmapClient(self.settings.amap_api_key,timeout=4)
        point=GeoPoint(name=node.name+'参考点',lat=node.lat,lon=node.lon)
        grouped={}
        for offer in offers:
            station=offer.from_station if side=='origin' else offer.to_station
            grouped.setdefault((offer.mode,station),[]).append(offer)
        result=[]
        for (mode,station),quotes in list(grouped.items())[:2]:
            name=station_identity(client,station,hub.query_name,mode)
            port=client.geocode(name,hub.query_name)
            origin,target=(point,port) if side=='origin' else (port,point)
            leg=client.driving_route(origin,target)
            leg.mode='taxi'
            if leg.minutes<=0 or (leg.distance_km and leg.distance_km>self.settings.transport_access_max_km):
                raise ToolError('surface_access_invalid','地面接入路线超出范围或耗时不合法')
            if leg.cost_estimate is not None:leg.cost_estimate*=max(1,ceil(req.group_size/4))
            leg.instructions += ['异地枢纽接入，按城市参考点计算；出租车费用为估算，未预订',
                                  '机场入口为查询参考点，实际航站楼应在出发前核对']
            if leg.cost_estimate is None:leg.instructions.append('路线费用未知，费用未计入')
            now=now_local()
            evidence=Evidence(kind='route',trip_id=self.runtime.trip_id if self.runtime else '',
                title=f'异地接入：{origin.name}→{target.name}',summary='；'.join(leg.instructions),
                source_name='高德地面路径',source_url=client.source_url,fact_type=FactType.TOOL_FACT,
                retrieved_at=now,payload={'legs':[leg.model_dump(mode='json')],'reference_point':True})
            leg.evidence_id=evidence.id
            if self.runtime:self.runtime.repo.save_evidence([evidence])
            result.append(SurfaceConnector(requested_city=node.name,via_city=hub.query_name,station=station,
                side=side,point=point,leg=leg,offer_ids=[o.id for o in quotes],evidence_id=evidence.id,
                source_url=client.source_url,retrieved_at=now,refresh_after=now+timedelta(minutes=30)))
        return result
