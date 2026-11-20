"""现有地图、交通、知识服务的只读 @tool 适配；身份、目的地和业务条件由服务端绑定。"""

from collections.abc import Callable
from datetime import date
from typing import Any, Literal

from langchain_core.tools import tool
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from app.domain.models import GeoPoint, PoiInfo, RouteLeg, TransportOffer, WeatherDay, TransportQueryResult
from app.tools.registry import bind_tool


class ToolInput(BaseModel):
    """所有工具参数拒绝未知字段，防止 owner/权限/任意 URL 被当成额外指令透传。"""

    model_config = ConfigDict(extra="forbid")


class EmptyInput(ToolInput):
    """服务端已绑定全部条件的工具不接受模型覆盖旅行需求。"""


class PoiInput(ToolInput):
    """只允许决定查询词与小规模候选数量；城市来自已确认旅行。"""

    keywords: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=8, ge=1, le=25)


class KnowledgeInput(ToolInput):
    """查询范围受绑定旅行和文档限制，模型不能传入其他用户或旅行。"""

    query: str = Field(max_length=4000)
    k: int = Field(default=6, ge=1, le=20)


def create_destination_tool(client,requirements,*,trip_id):
    @tool("amap_resolve_destination",args_schema=EmptyInput)
    def resolve():
        """定位绑定旅行中用户点名的景点，返回地图所属城市和坐标。"""
        from app.domain.destination import map_destination
        return map_destination(client,requirements())
    return bind_tool(resolve,trip_id)


class TransportInput(ToolInput):
    """方向仅决定查询哪一程，日期、人数与交通偏好来自服务端绑定需求。"""

    direction: Literal["outbound", "return"]


def create_amap_tools(client, requirements: Callable, *, trip_id, origin=None, destination=None):
    """保持地图业务实现不变，输出逐项校验后交给运行时记录元数据。"""

    @tool("amap_poi_search", args_schema=PoiInput)
    def poi_search(keywords: str, limit: int = 8):
        """在绑定旅行的目的地查询景点候选，不把人均消费当作门票。"""
        return TypeAdapter(list[PoiInfo]).validate_python(client.poi_search(keywords, requirements().destination_city, limit=limit))

    @tool("amap_weather", args_schema=EmptyInput)
    def weather():
        """读取绑定日期的天气；超预报日期继续保留未知状态。"""
        from datetime import timedelta
        req = requirements()
        dates = [req.start_date + timedelta(days=index) for index in range(req.days)] if req.start_date else []
        return TypeAdapter(list[WeatherDay]).validate_python(client.weather(req.destination_city, dates))

    @tool("amap_nearby_search", args_schema=PoiInput)
    def nearby_search(keywords: str, limit: int = 6):
        """查询服务端绑定景点周边的餐厅或酒店位置候选。"""
        return TypeAdapter(list[PoiInfo]).validate_python(client.nearby_search(keywords, requirements().destination_city, origin, limit=limit))

    @tool("amap_geocode_hotel", args_schema=EmptyInput)
    def geocode():
        """只解析绑定旅行的酒店地址，调用者不能改变城市或目标地址。"""
        req = requirements()
        return GeoPoint.model_validate(client.geocode(req.hotel.address, req.destination_city))

    @tool("amap_route", args_schema=EmptyInput)
    def route():
        """查询服务端选定的两点路线；不会暴露任意网络访问参数。"""
        return RouteLeg.model_validate(client.driving_route(origin, destination))

    scope = {"requirements": requirements().model_dump(mode="json"),
             "origin": origin.model_dump(mode="json") if origin else None,
             "destination": destination.model_dump(mode="json") if destination else None}
    return {item.name: bind_tool(item, trip_id, cache_scope=scope) for item in (poi_search, nearby_search, weather, geocode, route)}


def create_transport_search_tool(provider, requirements: Callable, *, trip_id, runtime=None, refresh_segments=None):
    """交通工具只获取报价候选，换乘、预算、已购票与约束继续在 TransportService 校验。"""

    @tool("search_transport", args_schema=TransportInput)
    def search_transport(direction: Literal["outbound", "return"]):
        """按绑定需求查询单程交通候选，不创建订单或承诺余票。"""
        req = requirements()
        from app.domain.planning_cache import cache_key
        dependencies = req.model_dump(mode='json', include={'origin_city','destination_city','start_date','end_date','travelers','allowed_modes','hubs','max_transfers','notes','additional_requirements','local_transport_preference'})
        dependencies.update(direction=direction, provider=type(provider).__name__, time_basis='station_v1', location_adapter='national_station_v2')
        if runtime:
            dependencies['configuration'] = str(runtime.settings.tripmate_contracts) + str(runtime.settings.tripmate_mcp_url) + str(runtime.settings.tripmate_city_codes)
            dependencies['search_limits'] = [runtime.settings.transport_search_max_transfers,runtime.settings.transport_search_hubs,
                runtime.settings.transport_combination_limit,runtime.settings.transport_access_max_km]
        key = cache_key('transport-offers', dependencies)
        cached = runtime.repo.read_planning_cache(trip_id, key) if runtime and not refresh_segments else None
        if cached:
            runtime.event('transport', 'cache_hit', '复用未过期的原始报价，重新筛选并计算全组费用')
            return TransportQueryResult.model_validate(cached).model_dump(mode='python')
        data = provider.refresh(direction, req, refresh_segments) if refresh_segments and hasattr(provider, "refresh") else provider.search(direction, req)
        # fixture/已存在的只读提供者继续返回列表，真实提供者携带各渠道失败和覆盖状态。
        if isinstance(data, list):
            data = TransportQueryResult(offers=TypeAdapter(list[TransportOffer]).validate_python(data),
                                        status="ok" if data else "empty")
        data = TransportQueryResult.model_validate(data)
        gaps=data.failures or any(row.get('status') in {'not_searched','unavailable','failed'} for row in data.coverage)
        if runtime and not refresh_segments and data.status in {'ok','partial'} and data.offers and not gaps:
            from app.domain.models import now_local
            now = now_local()
            ttl = float(runtime.settings.transport_refresh_seconds)
            for offer in data.offers:
                for deadline in (offer.refresh_after, offer.supplier_valid_until):
                    if deadline:
                        from datetime import datetime
                        current = datetime.now(deadline.tzinfo) if deadline.tzinfo else now
                        ttl = min(ttl, (deadline-current).total_seconds())
            for link in data.surface_connectors:
                ttl=min(ttl,(link.refresh_after-now).total_seconds())
            if ttl > 0:
                runtime.repo.write_planning_cache(trip_id, key, data.model_dump(mode='json'), ttl)
        return data.model_dump(mode="python")

    return bind_tool(search_transport, trip_id)


def create_transfer_route_tool(client, *, trip_id, station: str, station_city: str,
                               target: GeoPoint | None = None, target_city: str = "",
                               reverse: bool = False, target_is_station: bool = False,group_size:int=1,
                               station_mode:str|None=None,target_mode:str|None=None):
    """末段接驳：服务端绑定站点与目标点，只允许查这一段，不开放任意起终点。

    目标点未知时按目标城市参考点解析，并在结果里显式标记 `reference_point`，
    让上层不能把它当成用户真实家庭地址。`reverse=True` 用于「住处 → 车站」。
    """

    @tool("amap_transfer_route", args_schema=EmptyInput)
    def transfer_route():
        """查询服务端指定的「车站/机场 → 目标点」接驳路线；不修改旅行条件。"""
        from app.tools.surface_access import station_identity
        station_point = client.geocode(station_identity(client, station, station_city,station_mode), station_city)
        reference_point = target is None or not (target.has_coordinates or target.address or target.name)
        target_name=(target.address or target.name) if not reference_point else (target_city or station_city)
        if target_is_station:target_name=station_identity(client,target_name,target_city,target_mode)
        destination = target if target is not None and target.has_coordinates else client.geocode(
            target_name,
            target_city or station_city)
        if reference_point:
            destination = GeoPoint(name=f"{target_city or station_city}参考点", lat=destination.lat,
                                   lon=destination.lon, address=destination.address or "")
        origin, end = (destination, station_point) if reverse else (station_point, destination)
        leg = client.driving_route(origin, end)
        if leg.cost_estimate is not None:
            from math import ceil
            leg.cost_estimate*=max(1,ceil(group_size/4))
        leg.from_name, leg.to_name = origin.name or station, end.name
        return {"leg": leg.model_dump(mode="json"), "target": destination.model_dump(mode="json"),
                "reference_point": reference_point}

    return bind_tool(transfer_route, trip_id, cache_scope={
        "station": station, "station_city": station_city, "target_city": target_city,
        "target": target.model_dump(mode="json") if target else None, "reverse": reverse,
        "target_is_station":target_is_station,'group_size':group_size,
        'station_mode':station_mode,'target_mode':target_mode,'location_adapter':'national_station_v2'})


def create_knowledge_tools(store, trip_id, *, document_id=None, on_result=None):
    """检索、全文阅读分别适配；保留版本位置与原有回调，不改变检索或权限政策。"""

    @tool("search_knowledge", args_schema=KnowledgeInput)
    def search_knowledge(query: str, k: int = 6):
        """检索当前旅行有权读取的知识片段，返回引用与降级状态。"""
        metadata = {}
        def record(found):
            """只传检索诊断，命中原文继续由版本化片段承载。"""
            metadata.update(found.model_dump(mode="json", exclude={"items"}))
            if on_result:
                on_result(found)
        chunks = store.retrieve(trip_id, query, k=k, document_id=document_id, on_result=record)
        return {**metadata, "chunks": chunks}

    @tool("read_knowledge_document", args_schema=EmptyInput)
    def read_document():
        """明确读取服务端绑定的评审文档，权限及版本由原有存储层复查。"""
        return {"chunks": store.read_document(trip_id, document_id)}

    return {item.name: bind_tool(item, trip_id) for item in (search_knowledge, read_document)}
