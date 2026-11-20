"""资料 Agent：实时工具 + 本次旅行资料库检索，统一产出证据。

天气是资料 Agent 的一个工具，不为每种 API 建一个 Agent。
工具失败、超出预报范围、资料缺失都会成为显式证据或失败记录。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time as dt_time, timedelta
from typing import Any

from app.config import Settings
from app.domain.models import (
    Evidence,
    EvidenceStatus,
    FactType,
    GeoPoint,
    PoiInfo,
    RouteLeg,
    TripRequirements,
    WeatherDay,
    new_id,
    now_local,
)
from app.retrieval.store import DocumentStore
from app.tools.amap import AmapClient
from app.tools.base import RunContext
from app.tools.adapters import create_amap_tools, create_knowledge_tools
from app.tools.fixtures import (
    FIXTURE_DESTINATION_CITY,
    FIXTURE_SOURCE,
    fixture_hotel_location,
    fixture_pois,
    fixture_weather,
)
from app.tools.transport_service import estimate_leg

INTEREST_QUERIES = {
    "自然景观": "公园 风景区 湿地",
    "博物馆": "博物馆 展览馆",
    "人文古迹": "古迹 寺庙 历史建筑",
    "美食": "美食街",
    "摄影": "景点 观景台",
    "亲子": "亲子 公园",
    "购物": "商业街 购物中心",
}


@dataclass
class ResearchResult:
    evidence: list[Evidence] = field(default_factory=list)
    pois: list[PoiInfo] = field(default_factory=list)
    restaurants: list[PoiInfo] = field(default_factory=list)
    hotels: list[PoiInfo] = field(default_factory=list)
    weather: list[WeatherDay] = field(default_factory=list)
    routes: dict[str, dict[str, Any]] = field(default_factory=dict)
    failures: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def has_pois(self) -> bool:
        return bool(self.pois)

    def evidence_ids(self) -> set[str]:
        return {ev.id for ev in self.evidence if ev.status == EvidenceStatus.OK}


class ResearchAgent:
    def __init__(self, settings: Settings, store: DocumentStore, amap: AmapClient | None) -> None:
        self.settings = settings
        self.store = store
        self.amap = amap

    def run(self, req: TripRequirements, runtime: RunContext, *, message: str = "",
            refresh_places: bool = False) -> ResearchResult:
        req._offline_demo = self.settings.offline_demo
        result = ResearchResult()
        from app.domain.planning_cache import research_component
        if refresh_places:
            # 返工补查：跳过缓存重新查询景点事实，避免用同一份旧结果"修复"同一问题。
            self._collect_pois(req, runtime, result)
        else:
            research_component(self, 'pois', req, runtime, result)
        research_component(self, 'restaurants', req, runtime, result)
        research_component(self, 'hotels', req, runtime, result)
        from app.places.bridge import enrich_research
        enrich_research(req, runtime, result)
        research_component(self, 'weather', req, runtime, result)
        research_component(self, 'routes', req, runtime, result)
        self._collect_documents(req, runtime, result, message=message)
        return result

    # ---------- POI ----------
    def _collect_pois(self, req: TripRequirements, runtime: RunContext, result: ResearchResult) -> None:
        poi_fact = FactType.FIXTURE if self.settings.offline_demo else FactType.TOOL_FACT
        raw_pois: list[PoiInfo] = []
        if self.settings.offline_demo:
            if req.destination_city == FIXTURE_DESTINATION_CITY:
                raw_pois = fixture_pois()
            else:
                failure = {
                    "kind": "poi",
                    "code": "fixture_city_unsupported",
                    "message": f"离线演示只包含{FIXTURE_DESTINATION_CITY}的景点资料，不支持 {req.destination_city}，需配置真实资料服务",
                }
                result.failures.append(failure)
                result.evidence.append(self._failure_evidence(req, failure, runtime))
                return
        else:
            if not self.amap:
                failure = {
                    "kind": "poi",
                    "code": "amap_not_configured",
                    "message": "未配置 AMAP_API_KEY，无法查询景点资料",
                }
                result.failures.append(failure)
                result.evidence.append(self._failure_evidence(req, failure, runtime))
                return
            keywords: list[str] = list(req.destination_landmarks)
            for interest in req.interests or ["自然景观"]:
                keywords.append(INTEREST_QUERIES.get(interest, interest))
            keywords.append("景点")
            seen: set[str] = set()
            for keyword in dict.fromkeys(keywords):
                call = runtime.invoke_tool("research", create_amap_tools(self.amap, lambda: req, trip_id=runtime.trip_id)["amap_poi_search"],
                                           {"keywords": keyword, "limit": 8})
                if not call.ok:
                    result.failures.append(
                        {"kind": "poi", "code": call.error_code or "amap_failed", "message": call.error_message or ""}
                    )
                    continue
                for poi in call.data or []:
                    identity = f"{poi.provider}:{poi.id}" if poi.id else f"{poi.name}:{poi.location}"
                    if identity in seen:
                        continue
                    seen.add(identity)
                    poi.fact_type = FactType.TOOL_FACT
                    poi.source_name = "高德地图 POI"
                    if poi.indoor is None:
                        poi.indoor = _guess_indoor(poi.category)
                    raw_pois.append(poi)
            if not raw_pois:
                failure = {
                    "kind": "poi",
                    "code": "no_poi_evidence",
                    "message": "没有查询到可用景点资料，不能用模型常识补造景点",
                }
                result.failures.append(failure)
                result.evidence.append(self._failure_evidence(req, failure, runtime))
                return

        selected = self._select_pois(raw_pois, req)
        for poi in selected:
            evidence = self._poi_evidence(req, poi, runtime)
            poi.evidence_id = evidence.id
            result.evidence.append(evidence)
        result.pois = selected
        if not selected:
            failure = {
                "kind": "poi",
                "code": "no_poi_evidence",
                "message": "没有匹配到景点资料",
            }
            result.failures.append(failure)
            result.evidence.append(self._failure_evidence(req, failure, runtime))

    def _select_pois(self, pois: list[PoiInfo], req: TripRequirements) -> list[PoiInfo]:
        def score(poi: PoiInfo) -> tuple[int, float]:
            interest_match = 1 if any(
                interest in poi.category or poi.category in interest for interest in req.interests
            ) else 0
            return (interest_match, poi.rating or 0.0)

        ordered = sorted(pois, key=score, reverse=True)
        limit = max(4, self.settings.max_poi_candidates)
        selected = ordered[:limit]
        if not any(poi.indoor for poi in selected):
            indoor = next((poi for poi in ordered if poi.indoor and poi not in selected), None)
            if indoor:
                selected[-1] = indoor
        return selected

    def _poi_evidence(self, req: TripRequirements, poi: PoiInfo, runtime: RunContext) -> Evidence:
        ticket_text = (
            f"门票 ¥{poi.ticket_price:.0f}" if poi.ticket_price is not None else "票价未核验"
        )
        hours = f"{poi.open_time}-{poi.close_time}" if poi.open_time else "开放时间未核验"
        reservation = {
            "required": "需预约",
            "not_required": "无需预约",
            "unknown": "预约规则未核验",
        }.get(poi.reservation, "预约规则未核验")
        summary = f"{poi.category or '景点'}；{ticket_text}；{hours}；{reservation}"
        payload = poi.model_dump(mode="json")
        payload.update(
            {
                "open_time": poi.open_time,
                "close_time": poi.close_time,
                "closed_weekdays": poi.closed_weekdays,
                "reservation": poi.reservation,
                "reservation_note": poi.reservation_note,
                "ticket_price": poi.ticket_price,
                "ticket_known": poi.ticket_price is not None,
                "indoor": poi.indoor,
            }
        )
        return Evidence(
            id=new_id("ev"),
            trip_id=runtime.trip_id,
            kind="poi",
            title=poi.name,
            summary=summary,
            status=EvidenceStatus.OK,
            fact_type=poi.fact_type,
            source_name=poi.source_name or (FIXTURE_SOURCE if poi.fact_type == FactType.FIXTURE else "高德地图 POI"),
            retrieved_at=now_local(),
            applicable_date=req.start_date,
            payload=payload,
            query=f"{req.destination_city} {poi.name}",
        )

    def _collect_restaurants(self, req, runtime, result):
        self._collect_stays_meals(req, runtime, result, kind_filter='restaurant')

    def _collect_hotels(self, req, runtime, result):
        self._collect_stays_meals(req, runtime, result, kind_filter='hotel')

    def _collect_stays_meals(self,req,runtime,result,kind_filter=None):
        if self.settings.offline_demo or not self.amap:return
        anchor = next((p.location for p in result.pois if any(name in p.name for name in req.destination_landmarks)
                       and p.location and p.location.has_coordinates), None)
        if not anchor:
            anchor = next((p.location for p in result.pois if p.location and p.location.has_coordinates), None)
        tools=create_amap_tools(self.amap,lambda:req,trip_id=runtime.trip_id,origin=anchor)
        for kind,keyword in (("restaurant","餐厅"),("hotel","酒店")):
            if kind_filter and kind != kind_filter:continue
            if kind=="hotel" and req.hotel.booked:continue
            search=" ".join([*req.destination_landmarks,keyword])
            use_nearby = anchor is not None and hasattr(self.amap,"nearby_search")
            call=runtime.invoke_tool("research",tools["amap_nearby_search" if use_nearby else "amap_poi_search"],
                                     {"keywords":keyword if use_nearby else search,"limit":6})
            if use_nearby and call.ok and not call.data:
                call=runtime.invoke_tool("research",tools["amap_poi_search"],{"keywords":search,"limit":6})
            if not call.ok or not call.data:
                result.warnings.append("餐厅候选暂未查到" if kind=="restaurant" else "酒店候选暂未查到，保留住宿费用预留")
                continue
            import re
            pattern=r"餐饮|餐厅|餐馆|饭店|美食" if kind=="restaurant" else r"住宿|酒店|宾馆|旅馆|民宿"
            from app.tools.transport_service import haversine_km
            candidates=sorted([p for p in call.data if re.search(pattern,p.category+" "+p.name)],
                key=lambda p:(haversine_km(anchor,p.location) if anchor and p.location else 1e6,-(p.rating or 0)))
            if not candidates:continue
            for poi in candidates:
                ev=Evidence(id=new_id("ev"),trip_id=runtime.trip_id,kind=kind,title=poi.name,
                    summary=f"高德地图{poi.name}位置候选；未查询实时房价、房态或菜单价格",status=EvidenceStatus.OK,
                    fact_type=FactType.TOOL_FACT,source_name="高德地图 POI",payload=poi.model_dump(mode="json"))
                poi.evidence_id=ev.id;result.evidence.append(ev)
            if kind=="restaurant":result.restaurants=candidates
            else:result.hotels=candidates
            if kind=="hotel" and not req.hotel.name and not req.hotel.address and not req.hotel.location:
                choice=candidates[0]
                req.hotel.name=choice.name;req.hotel.location=choice.location
                req.hotel.address=choice.location.address if choice.location else ""
                req.hotel.note="系统推荐的住宿候选，未预订；费用按消费标准预留，房态与实际价格待核实"

    # ---------- weather ----------
    def _collect_weather(self, req: TripRequirements, runtime: RunContext, result: ResearchResult) -> None:
        dates = (
            [req.start_date + timedelta(days=i) for i in range(req.days)]
            if req.start_date and req.days
            else []
        )
        if self.settings.offline_demo:
            if req.destination_city != FIXTURE_DESTINATION_CITY or not req.start_date:
                result.warnings.append("离线演示没有该城市/日期的天气固定数据")
                return
            weather = fixture_weather(req.start_date, req.days)
        else:
            if not self.amap:
                failure = {"kind": "weather", "code": "amap_not_configured", "message": "未配置 AMAP_API_KEY，无法查询天气"}
                result.failures.append(failure)
                result.evidence.append(self._failure_evidence(req, failure, runtime))
                return
            call = runtime.invoke_tool("research", create_amap_tools(self.amap, lambda: req, trip_id=runtime.trip_id)["amap_weather"], {})
            if not call.ok:
                failure = {
                    "kind": "weather",
                    "code": call.error_code or "weather_failed",
                    "message": call.error_message or "天气查询失败",
                }
                result.failures.append(failure)
                result.evidence.append(self._failure_evidence(req, failure, runtime))
                return
            weather = call.data or []
        result.weather = weather
        for day in weather:
            known = day.condition != "未知"
            result.evidence.append(
                Evidence(
                    id=new_id("ev"),
                    kind="weather",
                    title=f"{day.date} 天气：{day.condition}",
                    summary=(
                        f"{day.condition}，{day.temp_low or '?'}–{day.temp_high or '?'}°C，{day.wind}"
                        if known
                        else day.note or "超出预报范围，天气未知"
                    ),
                    status=EvidenceStatus.OK if known else EvidenceStatus.UNKNOWN,
                    fact_type=day.fact_type,
                    source_name=day.source_name,
                    applicable_date=day.date,
                    valid_until=datetime.combine(day.date, dt_time(23, 59)),
                    payload={
                        "date": day.date.isoformat(),
                        "condition": day.condition,
                        "temp_high": day.temp_high,
                        "temp_low": day.temp_low,
                        "wind": day.wind,
                        "note": day.note,
                        "known": known,
                    },
                )
            )
            if not known:
                result.warnings.append(f"{day.date} 天气超出预报范围，未视为已知")

    # ---------- routes ----------
    def _collect_routes(self, req: TripRequirements, runtime: RunContext, result: ResearchResult) -> None:
        if not result.pois:
            return
        hotel = req.hotel.location if req.hotel.location and req.hotel.location.has_coordinates else None
        if hotel is None and self.settings.offline_demo:
            hotel = fixture_hotel_location(req)
            if hotel:
                req.hotel.location = hotel
        if hotel is None and not self.settings.offline_demo and self.amap and req.hotel.address:
            call = runtime.invoke_tool("research", create_amap_tools(self.amap, lambda: req, trip_id=runtime.trip_id)["amap_geocode_hotel"], {})
            if call.ok and call.data:
                hotel = call.data
                req.hotel.location = hotel
            else:
                result.warnings.append("酒店地址解析失败，未生成酒店相关路线")
        if hotel is None:
            failure = {
                "kind": "route",
                "code": "hotel_location_unavailable",
                "message": f"{req.destination_city}的酒店位置尚未确定，酒店相关接驳耗时和费用未核验；请补充地址或坐标",
            }
            result.failures.append(failure)
            result.warnings.append(failure["message"])
            result.evidence.append(self._failure_evidence(req, failure, runtime))
        matrix: dict[str, dict[str, Any]] = {}
        legs: list[RouteLeg] = []
        points = ([hotel] if hotel else []) + [
            poi.location for poi in result.pois if poi.location and poi.location.has_coordinates
        ]
        amap_checked = 0
        for origin in points:
            for destination in points:
                if origin is destination:
                    continue
                key = f"{origin.name}|{destination.name}"
                leg = estimate_leg(origin, destination, mode="taxi")
                if (
                    not self.settings.offline_demo
                    and self.amap
                    and origin is hotel
                    and amap_checked < 4
                ):
                    call = runtime.invoke_tool("research", create_amap_tools(
                        self.amap, lambda: req, trip_id=runtime.trip_id, origin=origin, destination=destination)["amap_route"], {})
                    if call.ok and call.data:
                        leg = call.data
                        amap_checked += 1
                    else:
                        result.warnings.append(f"{origin.name}→{destination.name} 路线查询失败，使用估算")
                matrix[key] = {
                    "minutes": leg.minutes,
                    "distance_km": leg.distance_km,
                    "cost": leg.cost_estimate,
                    "mode": leg.mode,
                    "fact_type": leg.fact_type.value,
                }
                legs.append(leg)
        evidence = Evidence(
            id=new_id("ev"),
            kind="route",
            title="市内路线与接驳时间",
            summary=f"共 {len(matrix)} 条路线；高德查询 {amap_checked} 条，其余为直线距离估算（非实时路况）",
            status=EvidenceStatus.OK,
            fact_type=FactType.TOOL_FACT if amap_checked else FactType.MODEL_ESTIMATE,
            source_name="高德路径规划 + 市内接驳估算",
            payload={
                "matrix": matrix,
                "legs": [leg.model_dump(mode="json") for leg in legs],
                "note": "估计算法：直线距离 × 1.35 路网系数，24km/h，另加 8 分钟等待；打车费用为估算，不是可下单报价",
            },
        )
        result.evidence.append(evidence)
        result.routes = matrix

    # ---------- 有边界的自主补查 ----------
    def react_fill(self, req: TripRequirements, runtime: RunContext, result: ResearchResult, llm=None):
        """在确定性查询之后，按真正缺失的字段补查；无缺失时不启动工具循环。"""
        from app.agents.react import ReactBudget, run_react

        if llm is None or not getattr(llm, "available", False) or not self.amap or self.settings.offline_demo:
            return None
        missing = [poi for poi in result.pois if not poi.open_time or poi.ticket_price is None]
        goals: list[str] = []
        if missing:
            goals.append("补查景点开放时间与门票：" + "、".join(poi.name for poi in missing[:4]))
        if not result.restaurants:
            goals.append("补查本次旅行目的地的餐厅位置候选")
        if not req.hotel.booked and not result.hotels:
            goals.append("补查酒店位置候选（只需要位置，不要房价）")
        if not goals:
            return None
        anchor = next((poi.location for poi in result.pois if poi.location and poi.location.has_coordinates), None)
        amap_tools = create_amap_tools(self.amap, lambda: req, trip_id=runtime.trip_id, origin=anchor)
        tools = {name: amap_tools[name] for name in ("amap_poi_search", "amap_nearby_search") if name in amap_tools}
        if any(poi.public_place_id for poi in result.pois):
            from app.places.query import PlaceInfoService
            from app.tools.places import create_place_info_tool
            tools["get_place_info"] = create_place_info_tool(
                PlaceInfoService(runtime.repo.db), runtime.actor, trip_id=runtime.trip_id,
                requirements=lambda: req, group=True)
        react = run_react(
            llm=llm, runtime=runtime, agent="research", prompt_name="research_react",
            goal="；".join(goals), mode="补查资料事实", tools=tools,
            hard_constraints={
                "origin_city": req.origin_city, "destination_city": req.destination_city,
                "start_date": req.start_date.isoformat() if req.start_date else None,
                "end_date": req.end_date.isoformat() if req.end_date else None,
                "travelers": req.travelers.model_dump(),
                "must_not_change": ["日期", "预算", "目的地", "人数", "交通方式", "固定安排"],
            },
            budget=ReactBudget(max_rounds=3, max_tool_calls=4, max_seconds=self.settings.tool_timeout_seconds * 2),
            seed={"missing_fields": [{"name": poi.name, "missing": [field for field in ("open_time", "ticket_price")
                                                                    if not getattr(poi, field)]} for poi in missing],
                  "known_pois": [poi.name for poi in result.pois],
                  "restaurants_known": bool(result.restaurants), "hotels_known": bool(result.hotels)},
        )
        self._apply_react(req, runtime, result, react)
        return react

    def _apply_react(self, req: TripRequirements, runtime: RunContext, result: ResearchResult, react) -> None:
        """只把 observation 中真实返回的字段写回；未返回的字段保持未知。"""
        from app.domain.models import PoiInfo
        import re

        by_name = {poi.name: poi for poi in result.pois}
        added_restaurant = added_hotel = False
        for observation in react.observations:
            if not observation.ok or not isinstance(observation.data, list):
                continue
            for raw in observation.data:
                if not isinstance(raw, dict):
                    continue
                try:
                    candidate = PoiInfo.model_validate(raw)
                except Exception:
                    continue
                existing = by_name.get(candidate.name)
                if existing is not None:
                    changed = False
                    if not existing.open_time and candidate.open_time:
                        existing.open_time, changed = candidate.open_time, True
                    if not existing.close_time and candidate.close_time:
                        existing.close_time, changed = candidate.close_time, True
                    if existing.ticket_price is None and candidate.ticket_price is not None:
                        existing.ticket_price, changed = candidate.ticket_price, True
                    if existing.rating is None and candidate.rating is not None:
                        existing.rating = candidate.rating
                    if changed:
                        evidence = self._poi_evidence(req, existing, runtime)
                        existing.evidence_id = evidence.id
                        result.evidence.append(evidence)
                        result.warnings.append(f"工具循环补查了“{existing.name}”的缺失字段")
                    continue
                if re.search(r"餐饮|餐厅|餐馆|饭店|美食", candidate.category + " " + candidate.name):
                    if not added_restaurant and not result.restaurants:
                        evidence = self._poi_evidence(req, candidate, runtime)
                        candidate.evidence_id = evidence.id
                        result.restaurants = [candidate]
                        result.evidence.append(evidence)
                        added_restaurant = True
                elif re.search(r"住宿|酒店|宾馆|旅馆|民宿", candidate.category + " " + candidate.name):
                    if not added_hotel and not result.hotels and not req.hotel.booked:
                        evidence = self._poi_evidence(req, candidate, runtime)
                        candidate.evidence_id = evidence.id
                        result.hotels = [candidate]
                        result.evidence.append(evidence)
                        added_hotel = True
        runtime.event("research", "react_result",
                      f"资料工具循环结束：{react.status}（{react.rounds} 轮 / {react.tool_calls} 次调用）",
                      status="ok" if react.status == "completed" else "warning",
                      payload={key: value for key, value in react.public().items() if key != "observations"})

    # ---------- documents ----------
    def _collect_documents(
        self, req: TripRequirements, runtime: RunContext, result: ResearchResult, *, message: str = ""
    ) -> None:
        query = " ".join(
            [req.destination_city, *req.interests, req.additional_requirements, message, "景点 交通 预约 开放 酒店"]
        )
        def record_retrieval(found):
            """即使没有命中也记录检索状态；事件不复制正文、查询或私人文档标题。"""
            runtime.event("research", "knowledge_retrieval", f"资料检索返回 {len(found.items)} 个片段",
                          status="warning" if found.degraded_reason else "ok",
                          payload=found.model_dump(mode="json", exclude={"items"}))
        # 检索失败保留失败证据，不能把预算用尽或权限错误解释成无相关资料。
        tool = create_knowledge_tools(self.store, runtime.trip_id, on_result=record_retrieval)["search_knowledge"]
        call = runtime.invoke_tool("research", tool, {"query": query, "k": 6}, fact_type=FactType.USER_DOCUMENT)
        if not call.ok:
            failure = {"kind": "document", "code": call.error_code, "message": call.error_message}
            result.failures.append(failure)
            result.evidence.append(self._failure_evidence(req, failure, runtime))
            return
        chunks = call.data["chunks"]
        if not chunks:
            return
        evidence = self.store.evidence_for_chunks(runtime.trip_id, chunks, query=query)
        result.evidence.extend(evidence)

    def _failure_evidence(
        self, req: TripRequirements | None, failure: dict[str, str], runtime: RunContext
    ) -> Evidence:
        return Evidence(
            trip_id=runtime.trip_id,
            kind=failure.get("kind", "unknown"),
            title="资料查询失败",
            summary=failure.get("message", ""),
            status=EvidenceStatus.FAILED,
            fact_type=FactType.UNVERIFIED,
            source_name="tool",
            failure_code=failure.get("code"),
            failure_message=failure.get("message"),
        )


def _guess_indoor(category: str) -> bool | None:
    if any(token in category for token in ("博物馆", "展览馆", "美术馆", "科技馆", "纪念馆")):
        return True
    if any(token in category for token in ("公园", "风景", "广场", "街区", "寺庙", "山", "湖")):
        return False
    return None
