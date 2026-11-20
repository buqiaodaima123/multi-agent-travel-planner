"""由全国地点目录驱动的分段查询；只组合真实报价，不生成虚构班次或联程保障。"""
from datetime import timedelta
from hashlib import sha256
import json

from app.domain.models import TransportQueryResult, now_local
from app.errors import ToolError
from app.tools.execution import check_execution, remaining_timeout, suboperation_scope
from app.tools.national_locations import NationalLocations

KINDS={'flight_direct':{'flight'},'train_direct':{'train'},'flight_transfer':{'flight'},
       'train_transfer':{'train'},'air_rail':{'flight','train'}}


class JourneySearchProvider:
    mode='mcp'
    fixture=False

    def __init__(self,settings,direct,*,runtime=None,catalog=None,surface=None):
        self.settings,self.direct,self.runtime=settings,direct,runtime
        self.catalog=catalog or NationalLocations(settings)
        if surface is None and settings.amap_api_key:
            from app.tools.surface_access import SurfaceAccess
            surface=SurfaceAccess(settings,runtime=runtime)
        self.surface=surface

    def _used(self):
        if self.runtime is None:return 0
        with self.runtime.repo.db.connect() as conn:
            return conn.execute('SELECT COUNT(*) FROM mcp_requests WHERE run_id=? AND business=1',
                                (self.runtime.run_id,)).fetchone()[0]

    def _query(self,req,direction,left,right,day,modes,*,refresh=False):
        bound=req.model_copy(deep=True)
        bound.origin_city,bound.destination_city=(left,right) if direction=='outbound' else (right,left)
        bound.start_date=bound.end_date=day
        bound.allowed_modes=list(modes)
        bound.hubs=[]
        configuration=[self.settings.tripmate_mcp_url,self.settings.tripmate_contracts,self.settings.tripmate_city_codes]
        key='journey-leg:'+sha256(json.dumps([left,right,str(day),direction,modes,configuration],sort_keys=True).encode()).hexdigest()
        if self.runtime and not refresh:
            cached=self.runtime.repo.read_planning_cache(self.runtime.trip_id,key)
            if cached:
                self.runtime.event('transport','cache_hit','复用同一日期、方向和交通方式的已查分段报价')
                return TransportQueryResult.model_validate(cached)
        result=self.direct.search(direction,bound)
        if isinstance(result,list):result=TransportQueryResult(offers=result,status='ok' if result else 'empty')
        result=TransportQueryResult.model_validate(result)
        if self.runtime and result.offers and not result.failures:
            ttl=float(self.settings.transport_refresh_seconds)
            for offer in result.offers:
                for deadline in (offer.refresh_after,offer.supplier_valid_until):
                    if deadline:
                        from datetime import datetime
                        ttl=min(ttl,(deadline-(datetime.now(deadline.tzinfo) if deadline.tzinfo else now_local())).total_seconds())
            if ttl>0:self.runtime.repo.write_planning_cache(self.runtime.trip_id,key,result.model_dump(mode='json'),ttl)
        return result

    def refresh(self,direction,req,segments):
        """只刷新原方案的实际分段与日期；不重新进行全网中转搜索。"""
        result=TransportQueryResult();seen=set()
        for segment in segments:
            key=(segment.from_city,segment.to_city,segment.depart.date(),segment.mode)
            if key in seen:continue
            seen.add(key)
            data=self._query(req,direction,*key[:3],[key[3]],refresh=True)
            result.offers.extend(data.offers);result.failures.extend(data.failures)
            result.location_lookups.extend(data.location_lookups)
            result.rail_location_lookups.extend(data.rail_location_lookups)
            if any(f.get('code')=='mcp_supplier_insufficient_balance' for f in data.failures):break
        result.status='partial' if result.offers and result.failures else 'ok' if result.offers else 'failed'
        return result

    def search(self,direction,req):
        source,target=(req.origin_city,req.destination_city) if direction=='outbound' else (req.destination_city,req.origin_city)
        day=req.start_date if direction=='outbound' else req.end_date
        modes=list(dict.fromkeys(m for m in req.allowed_modes if m in {'flight','train'}))
        result=TransportQueryResult();queries={};coverage=[]
        start_used=self._used()
        quota=max(1,self.settings.transport_max_queries//2)
        limit=req.max_transfers if req.max_transfers is not None else self.settings.transport_search_max_transfers
        stopped=False

        def ground(node,hub,quotes,side):
            try:
                with suboperation_scope(8):
                    return self.surface(req,node,hub,quotes,side)
            except ToolError as exc:
                check_execution()
                coverage.append({'kind':'surface_'+side,'via':hub.query_name,'status':'unavailable','reason':exc.code})
                return []

        def query(left,right,date,*,required=False):
            nonlocal stopped
            key=(left,right,date)
            if key in queries:return queries[key]
            check_execution()
            # 为另一方向保留额度。只在启动前停止，不吞掉已经发生的超时或取消。
            used=self._used()
            if not required and (used-start_used+len(modes)>quota or used+len(modes)>self.settings.transport_max_queries
                                 or remaining_timeout(self.settings.transport_tool_timeout_seconds)<6):
                coverage.append({'from':left,'to':right,'date':str(date),'status':'not_searched','reason':'query_or_time_budget'})
                stopped=True
                return TransportQueryResult(status='failed')
            try:
                seconds = (self.settings.transport_tool_timeout_seconds if required
                           else self.settings.transport_leg_timeout_seconds)
                with suboperation_scope(seconds):
                    data=self._query(req,direction,left,right,date,modes)
            except ToolError as exc:
                if exc.code not in {'tool_timeout','mcp_timeout','journey_search_time_exhausted'}:raise
                check_execution()  # 父工具已取消或超时仍必须整体失败，不能采用迟到结果。
                data=TransportQueryResult(status='failed',failures=[{'mode':'all','code':'journey_leg_timeout',
                    'message':'本段查询未在分段时间内完成，其他已完成查询结果保留'}])
            queries[key]=data
            result.offers.extend(data.offers);result.failures.extend(data.failures)
            result.location_lookups.extend(data.location_lookups)
            result.rail_location_lookups.extend(data.rail_location_lookups)
            result.warnings.extend(data.warnings)
            if any(f.get('code')=='mcp_supplier_insufficient_balance' for f in data.failures):stopped=True
            coverage.append({'from':left,'to':right,'date':str(date),'modes':modes,'status':data.status,
                             'records':len(data.offers),'failure_codes':list(dict.fromkeys(f.get('code') for f in data.failures))})
            return data

        baseline=query(source,target,day,required=True)
        blocked=any(f.get('code') in {'mcp_auth_failed','mcp_access_denied','mcp_auth_not_configured','mcp_configuration_invalid','mcp_supplier_insufficient_balance'} for f in baseline.failures)
        if limit and not blocked:
            try:
                with suboperation_scope(10):
                    origin_node=self.catalog.resolve_city(source)
                    target_node=self.catalog.resolve_city(target)
                    hubs=self.catalog.hubs(origin_node,target_node,limit=self.settings.transport_search_hubs,allowed=req.hubs)
                coverage.append({'kind':'location_catalog','status':'ok','origin':origin_node.public(),
                                 'destination':target_node.public(),'hubs':[h.public() for h in hubs]})
            except ToolError as exc:
                check_execution()
                hubs=[]
                coverage.append({'kind':'location_catalog','status':'unavailable','reason':exc.code})
                result.warnings.append('中转地点目录未完成查询；不能据此判断没有中转路线')
                if exc.code=='location_ambiguous':
                    result.failures.append({'mode':'location','code':exc.code,'message':exc.message})
            reached={source:{day}}
            for hub in hubs:
                if stopped:break
                hub_name=hub.query_name
                first=query(source,hub_name,day)
                dates={offer.arrive.date() for offer in first.offers}
                # 跨夜衔接纳入明确日期；接口日期仍绑定于本次旅行范围。
                dates.update(offer.arrive.date()+timedelta(days=1) for offer in first.offers if offer.arrive.hour>=18)
                dates={d for d in dates if req.start_date<=d<=req.end_date}
                if not dates and self.surface and modes:dates={day}
                reached[hub_name]=dates
                for date in sorted(dates):
                    if stopped:break
                    last=query(hub_name,target,date)
                    if self.surface and not first.offers and last.offers and remaining_timeout(self.settings.transport_tool_timeout_seconds)>10:
                        result.surface_connectors.extend(ground(origin_node,hub,last.offers,'origin'))
                    if self.surface and first.offers and not last.offers and remaining_timeout(self.settings.transport_tool_timeout_seconds)>10:
                        result.surface_connectors.extend(ground(target_node,hub,first.offers,'destination'))
            if limit>=2 and not stopped:
                # 支持 铁路→航空→航空、航空→航空→铁路 等三段路线。
                for first in hubs:
                    for second in hubs:
                        if first.id==second.id or stopped:continue
                        for date in sorted(reached.get(first.query_name,())):
                            if stopped:break
                            middle=query(first.query_name,second.query_name,date)
                            if self.surface and middle.offers and remaining_timeout(self.settings.transport_tool_timeout_seconds)>10:
                                result.surface_connectors.extend(ground(origin_node,first,middle.offers,'origin'))
                                result.surface_connectors.extend(ground(target_node,second,middle.offers,'destination'))
                            for last_day in sorted({o.arrive.date() for o in middle.offers if o.arrive.date()<=req.end_date}):
                                if stopped:break
                                query(second.query_name,target,last_day)
        for kind,needed in KINDS.items():
            excluded=not needed<=set(modes) or ('transfer' in kind or kind=='air_rail') and not limit
            coverage.append({'kind':kind,'status':'excluded_by_conditions' if excluded else
                             'partial_search' if limit else 'queried','max_transfers_searched':limit,
                             'note':'仅覆盖实际记录的地点、日期与查询；目录存在不代表有可运营班次'})
        if not result.offers and limit and not any(f.get('code')=='mcp_supplier_insufficient_balance' for f in result.failures):
            result.failures.insert(0,{'mode':'all','code':'transport_search_incomplete',
                'message':'已查询范围尚未取得可行报价；中转覆盖有限或存在失败，不能据此判断整条路线不可达'})
        result.offers=list({o.id:o for o in result.offers}.values())
        result.failures=list({json.dumps(f,sort_keys=True):f for f in result.failures}.values())
        result.warnings=list(dict.fromkeys(result.warnings))
        result.coverage=coverage
        result.status=('partial' if result.failures or result.warnings or limit else 'ok') if result.offers else 'failed' if result.failures else 'empty'
        return result
