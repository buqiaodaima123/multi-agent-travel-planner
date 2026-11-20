"""高德地图 Web 服务适配。

覆盖地理编码、POI 搜索、驾车/步行路线和天气预报。任何失败都抛出 ToolError，
由调用方记录为显式失败证据；不会返回空列表却宣称“查询成功”。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any

import httpx

from app.domain.models import FactType, GeoPoint, PoiInfo, RouteLeg, WeatherDay
from app.errors import ToolError
from app.tools.execution import remaining_timeout, check_execution

BASE_URL = "https://restapi.amap.com/v3"


class AmapClient:
    def __init__(self, api_key: str, *, timeout: float = 15.0, public_cache=None) -> None:
        if not api_key:
            raise ToolError("amap_not_configured", "未配置 AMAP_API_KEY，无法查询地图、路线或天气")
        self.api_key = api_key
        self.timeout = timeout
        self.public_cache = public_cache
        self.last_cache_info = None
        self.source_url = "https://lbs.amap.com/api/webservice/guide/api/direction"

    def _request(self, path: str, params: dict[str, Any]) -> dict[str, Any]:
        check_execution()
        self.last_cache_info = None
        if self.public_cache:
            cached=self.public_cache.get(path,params,self.api_key)
            check_execution()
            if cached:
                self.last_cache_info={'hit':True,'fetched_at':cached['fetched_at'],'expires_at':cached['expires_at']}
                return cached['data']
        payload = {**params, "key": self.api_key, "output": "JSON"}
        from app.workflow.telemetry import external_call
        try:
            # 每次请求使用本轮工具剩余时间；HTTP 分阶段超时后仍需检查总截止时间。
            with httpx.Client(timeout=remaining_timeout(self.timeout), trust_env=False) as client:
                with external_call("amap", path) as call:
                    response = client.get(f"{BASE_URL}{path}", params=payload)
                    check_execution()
                    response.raise_for_status()
                    data = response.json()
                    check_execution()
                    if str(data.get("status", "")) != "1":
                        call.error_code = "amap_api_error"
        except httpx.TimeoutException as exc:
            raise ToolError("amap_timeout", f"高德接口超时（{self.timeout:.0f}s）") from exc
        except httpx.HTTPStatusError as exc:
            code = {401: "amap_auth_failed", 403: "amap_auth_failed", 429: "amap_rate_limited"}.get(
                exc.response.status_code, "amap_service_unavailable" if exc.response.status_code >= 500 else "amap_http_error")
            raise ToolError(code, "高德服务返回请求错误") from exc
        except httpx.HTTPError as exc:
            raise ToolError("amap_network_error", "高德服务网络请求失败") from exc
        except ValueError as exc:
            raise ToolError("amap_invalid_json", "高德接口返回了无法解析的 JSON") from exc
        status = str(data.get("status", ""))
        if status != "1":
            raise ToolError(
                "amap_api_error",
                f"高德接口返回错误：{data.get('info', '未知错误')} ({data.get('infocode', '')})",
                details={"info": data.get("info"), "infocode": data.get("infocode")},
            )
        if self.public_cache:
            stored=self.public_cache.put(path,params,self.api_key,data)
            check_execution()
            if stored:
                self.last_cache_info={'hit':False,'fetched_at':stored['fetched_at'],'expires_at':stored['expires_at']}
        return data

    def geocode(self, address: str, city: str = "") -> GeoPoint:
        data = self._request("/geocode/geo", {"address": address, "city": city})
        geocodes = data.get("geocodes") or []
        if not geocodes:
            raise ToolError("amap_no_result", f"高德未找到地址：{address}")
        first = geocodes[0]
        lon_str, lat_str = str(first.get("location", ",")).split(",", 1)
        return GeoPoint(
            name=first.get("formatted_address") or address,
            lat=float(lat_str),
            lon=float(lon_str),
            address=first.get("formatted_address") or address,
        )

    def poi_search(self, keywords: str, city: str, *, limit: int = 10) -> list[PoiInfo]:
        data = self._request(
            "/place/text",
            {
                "keywords": keywords,
                "city": city,
                "citylimit": "true",
                "offset": str(min(limit, 25)),
                "page": "1",
                "extensions": "all",
            },
        )
        return self._parse_pois(data)

    def nearby_search(self, keywords: str, city: str, origin: GeoPoint, *, limit: int = 6) -> list[PoiInfo]:
        data = self._request("/place/around", {"location": f"{origin.lon},{origin.lat}", "keywords": keywords,
            "city": city, "radius": "5000", "sortrule": "distance", "offset": str(min(limit,25)),
            "page": "1", "extensions": "all"})
        return self._parse_pois(data)

    @staticmethod
    def _parse_pois(data):
        pois = data.get("pois") or []
        result: list[PoiInfo] = []
        for raw in pois:
            location = str(raw.get("location", ""))
            if "," not in location:
                continue
            lon_str, lat_str = location.split(",", 1)
            biz = raw.get("biz_ext") or {}
            open_time, close_time = _parse_open_time(str(biz.get("open_time") or raw.get("open_time") or ""))
            rating = _to_float(biz.get("rating"))
            result.append(
                PoiInfo(
                    id=str(raw.get("id") or ""),
                    provider="amap",
                    adcode=str(raw.get("adcode") or ""),
                    name=str(raw.get("name") or "").strip(),
                    category=str(raw.get("type") or ""),
                    indoor=None,
                    location=GeoPoint(
                        name=str(raw.get("name") or ""),
                        lat=float(lat_str),
                        lon=float(lon_str),
                        address=str(raw.get("address") or ""),
                    ),
                    ticket_price=None,  # POI 人均消费不是已核验门票，不能用来确认预算。
                    open_time=open_time,
                    close_time=close_time,
                    suggested_minutes=120,
                    reservation="unknown",
                    rating=rating,
                    source_name="高德地图 POI",
                    fact_type=FactType.TOOL_FACT,
                )
            )
        return [poi for poi in result if poi.name]

    def weather(self, city: str, dates: list[date] | None = None) -> list[WeatherDay]:
        data = self._request("/weather/weatherInfo", {"city": city, "extensions": "all"})
        forecasts = (data.get("forecasts") or [{}])[0]
        casts = forecasts.get("casts") or []
        by_date: dict[str, dict[str, Any]] = {}
        for cast in casts:
            value = str(cast.get("date") or "")
            if value:
                by_date[value] = cast
        if not dates:
            dates = []
            for value in by_date:
                try:
                    dates.append(date.fromisoformat(value))
                except ValueError:
                    continue
        result: list[WeatherDay] = []
        today = date.today()
        for target in dates:
            cast = by_date.get(target.isoformat())
            if cast:
                result.append(
                    WeatherDay(
                        date=target,
                        condition=str(cast.get("dayweather") or cast.get("nightweather") or "未知"),
                        temp_high=_to_float(cast.get("daytemp")),
                        temp_low=_to_float(cast.get("nighttemp")),
                        wind=f"{cast.get('daywind', '')} {cast.get('daypower', '')}".strip(),
                        source_name="高德天气",
                        fact_type=FactType.TOOL_FACT,
                        note=("来自高德天气预报" + (f"；源数据获取于 {self.last_cache_info['fetched_at']}" if self.last_cache_info else '')),
                    )
                )
            else:
                result.append(
                    WeatherDay(
                        date=target,
                        condition="未知",
                        source_name="高德天气",
                        fact_type=FactType.UNVERIFIED,
                        note=f"超出当前预报范围（查询日 {today.isoformat()}），不视为已知天气",
                    )
                )
        return result

    def driving_route(self, origin: GeoPoint, destination: GeoPoint) -> RouteLeg:
        return self._route("/direction/driving", origin, destination, mode="taxi")

    def walking_route(self, origin: GeoPoint, destination: GeoPoint) -> RouteLeg:
        return self._route("/direction/walking", origin, destination, mode="walk")

    def transit_route(self,origin:GeoPoint,destination:GeoPoint,city:str,departure:datetime) -> RouteLeg:
        data=self._request('/direction/transit/integrated',{'origin':f'{origin.lon},{origin.lat}',
            'destination':f'{destination.lon},{destination.lat}','city':city,'cityd':city,'strategy':'0',
            'date':departure.date().isoformat(),'time':departure.strftime('%H:%M'),'extensions':'all'})
        routes=data.get('route',{}).get('transits') or []
        available=[]
        for route in routes:
            instructions=[]
            for segment in route.get('segments',[]):
                walking=segment.get('walking') or {}
                distance=_to_float(walking.get('distance')) or 0
                if distance>0:instructions.append(f'步行约{round(distance)}米')
                lines=(segment.get('bus') or {}).get('buslines') or []
                if lines:
                    line=lines[0];name=line.get('name','公共交通')
                    instructions.append(f"{line.get('departure_stop',{}).get('name','上车站')} → {line.get('arrival_stop',{}).get('name','下车站')}：{name}（{line.get('via_num',0)}站区间）")
            duration=_to_float(route.get('duration'))
            if not duration or not any((s.get('bus') or {}).get('buslines') for s in route.get('segments',[])):continue
            available.append(RouteLeg(from_name=origin.name,to_name=destination.name,mode='transit',
                minutes=max(1,round(duration/60)),distance_km=(_to_float(route.get('distance')) or 0)/1000,
                cost_estimate=_to_float(route.get('cost')),fact_type=FactType.TOOL_FACT,instructions=instructions))
        if not available:raise ToolError('amap_no_transit','当前地点和时段未查到公交地铁路线')
        return min(available,key=lambda r:(r.minutes,r.cost_estimate if r.cost_estimate is not None else 1e6))

    def _route(self, path: str, origin: GeoPoint, destination: GeoPoint, *, mode: str) -> RouteLeg:
        if not origin.has_coordinates or not destination.has_coordinates:
            raise ToolError("amap_missing_coordinates", "路线查询缺少经纬度")
        data = self._request(
            path,
            {
                "origin": f"{origin.lon},{origin.lat}",
                "destination": f"{destination.lon},{destination.lat}",
            },
        )
        route = data.get("route") or {}
        paths = route.get("paths") or []
        if not paths:
            raise ToolError("amap_no_route", f"高德未返回 {origin.name}→{destination.name} 的路线")
        first = paths[0]
        distance_m = _to_float(first.get("distance")) or 0.0
        duration_s = _to_float(first.get("duration")) or 0.0
        taxi_cost = _to_float(route.get("taxi_cost"))
        return RouteLeg(
            from_name=origin.name,
            to_name=destination.name,
            mode=mode,
            minutes=max(1, int(round(duration_s / 60))),
            distance_km=round(distance_m / 1000, 1),
            cost_estimate=taxi_cost,
            fact_type=FactType.TOOL_FACT,
        )


def _to_float(value: Any) -> float | None:
    if value in (None, "", [], {}):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_open_time(value: str) -> tuple[str, str]:
    if not value:
        return "", ""
    normalized = value.replace("：", ":").replace("–", "-").replace("—", "-")
    parts = normalized.split("-")
    if len(parts) == 2:
        return parts[0].strip(), parts[1].strip()
    return "", ""
