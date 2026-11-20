"""交通查询、换乘组合、门到门时间与候选推荐。

Agent 不凭文字推测换乘是否可行；衔接、加总、筛选都在这里确定性完成。
第一版支持 fixture 与可选的 MCP 数据源；MCP 响应结构尚未真实联调，
失败会显式记录，不会用模型补造票价。

候选分三层，不能互相替代：
原始查询记录 → 标准化后的有效候选 → 满足硬性条件的候选；
`TransportPlan.candidates` 是参与往返组合与预算比较的计算池，
`TransportPlan.options` 只是向用户展示的推荐候选。
"""

from __future__ import annotations

import math
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

from app.config import Settings
from app.domain.models import (
    Evidence,
    EvidenceStatus,
    FactType,
    GeoPoint,
    PurchasedTicket,
    RouteLeg,
    TransportFilters,
    TransportOffer,
    TransportOption,
    TransportPlan,
    TripRequirements,
    new_id,
)
from app.domain.door_to_door import (  # noqa: F401  统一时间常量与算法在这里维护
    ACCESS_HOME_MINUTES,
    ACCESS_HOTEL_MINUTES,
    CHECKIN_MINUTES,
    HOTEL_CHECKIN_MINUTES,
    TransferPlan,
    outbound_timeline,
    return_timeline,
)
from app.errors import ToolError
from app.tools.base import RunContext, ToolResult
from app.tools.tripmatch import MCPTransportProvider
from app.domain.models import TransportQueryResult
from decimal import Decimal
from app.tools.fixtures import FIXTURE_SOURCE, fixture_transport_offers

EARTH_RADIUS_KM = 6371.0

# 夜间出行的判定：起飞或到达在 00:00-05:59，统一解释器、执行与说明的边界。
# 只用于"用户明确不坐夜班/红眼"这一类记忆限制；没有该限制时不参与筛选。
NIGHT_DEPART_BEFORE = 6
NIGHT_ARRIVE_BEFORE = 6


def station_change_count(option: TransportOption) -> int:
    """仅用于候选分层：同设施衔接与跨站衔接保留不同代表，费用仍须实查。"""
    def facility(segment, name):
        return name.strip().removesuffix('火车站').removesuffix('站') if segment.mode == 'train' else name.strip()
    return sum(left.mode != right.mode or facility(left, left.to_station) != facility(right, right.from_station)
               for left, right in zip(option.segments, option.segments[1:]))


def is_night_offer(offer: TransportOffer) -> bool:
    """该班次是否属于夜间出行（红眼/夜班）。判定只看本地时刻，不看跨日。"""
    return offer.depart.hour < NIGHT_DEPART_BEFORE or offer.arrive.hour < NIGHT_ARRIVE_BEFORE


def violates_night_filter(offer: TransportOffer, filters: TransportFilters) -> bool:
    """按限制明确指定的交通方式判夜班，普通候选与已购票使用相同逻辑。"""
    return (filters.avoid_night and (not filters.night_modes or offer.mode in filters.night_modes)
            and is_night_offer(offer))


def transport_constraint_violations(option: TransportOption, req: TripRequirements,
                                    filters: TransportFilters | None) -> list[tuple[str, str]]:
    """检查完整方案是否满足需求与记忆的交集，锁定票同样必须显式说明冲突。"""
    allowed = set(req.allowed_modes or ["flight", "train"])
    if filters is not None and filters.allowed_modes is not None:
        allowed &= set(filters.allowed_modes)
    if filters is not None:
        allowed -= set(filters.excluded_modes)
    issues: list[tuple[str, str]] = []
    if option.origin_connector or option.destination_connector:
        from app.tools.surface_access import ground_access_excluded
        if ground_access_excluded(req):
            issues.append(('surface_access_excluded','当前异地枢纽接入使用出租车，与用户明确限制冲突'))
    if any(segment.mode not in allowed for segment in option.segments):
        issues.append(("allowed_modes", "交通方式与本次需求/记忆限制的交集不符"))
    if filters is not None and any(violates_night_filter(segment, filters) for segment in option.segments):
        issues.append(("avoid_night", "已选方案包含记忆明确排除的凌晨班次"))
    limit = req.max_transfers
    if filters is not None and filters.max_transfers is not None:
        limit = min(limit, filters.max_transfers) if limit is not None else filters.max_transfers
    if limit is not None and option.transfers > limit:
        issues.append(("max_transfers", f"换乘 {option.transfers} 次，超过适用上限 {limit} 次"))
    return issues


def planning_blocker(option: TransportOption, req: TripRequirements) -> str | None:
    """方案不能进入规划计算的**具体**原因；None 表示可以进入。

    时间可行、票价未知、余票未核验、已售罄、价格不完整是不同状态，不能合并成
    “没有可用方案”。未知价格不算 0 元，也不代表不能估算规划。
    """
    if not option.feasible or not option.time_feasible:
        first = next((item.get("code") for item in option.blocking if item.get("category") == "time"), None)
        return first or "time_infeasible"
    if option.availability_status == "sold_out" or any(s.availability_status=='sold_out' or
            (s.seats_available is not None and s.seats_available<req.travelers.paying) for s in option.segments):
        return "sold_out"
    if option.price_status == "unknown":
        external = any(segment.quote_provider for segment in option.segments)
        if external and all(segment.availability_status != "sold_out" and
                            (segment.seats_available is None or segment.seats_available >= req.travelers.paying)
                            for segment in option.segments):
            # 有票面价但附加费用未确认可以估算规划；完全未知且无外部报价才排除。
            return None
        return "price_unavailable"
    return None


def can_plan_option(option, req):
    """时间规划与购票状态分别判断；只允许未知字段，明确售罄或已知不足不能作为推荐。"""
    return planning_blocker(option, req) is None


def haversine_km(a: GeoPoint, b: GeoPoint) -> float:
    if not a.has_coordinates or not b.has_coordinates:
        return 0.0
    lat1, lon1 = math.radians(a.lat), math.radians(a.lon)
    lat2, lon2 = math.radians(b.lat), math.radians(b.lon)
    dlat, dlon = lat2 - lat1, lon2 - lon1
    h = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2) ** 2
    return 2 * EARTH_RADIUS_KM * math.asin(math.sqrt(h))


def estimate_leg(origin: GeoPoint, destination: GeoPoint, *, mode: str = "taxi") -> RouteLeg:
    """市内接驳估算：路网系数 + 平均车速 + 等待时间，明确标记为估算。"""
    if not origin.has_coordinates or not destination.has_coordinates:
        raise ToolError("route_missing_coordinates", f"{origin.name}→{destination.name} 缺少坐标，无法估算路线")
    straight = haversine_km(origin, destination)
    distance = round(straight * 1.35, 1)
    if mode == "walk":
        minutes = max(1, int(math.ceil(distance / 4.5 * 60)))
        cost = 0.0
    elif mode == "metro":
        minutes = max(5, int(math.ceil(distance / 25 * 60)) + 8)
        cost = 4.0
    else:
        minutes = max(5, int(math.ceil(distance / 24 * 60)) + 8)
        cost = round(13 + 2.5 * distance, 1)
    return RouteLeg(
        from_name=origin.name,
        to_name=destination.name,
        mode=mode,
        minutes=minutes,
        distance_km=distance,
        cost_estimate=cost,
        fact_type=FactType.MODEL_ESTIMATE,
    )


def _min_connection(prev: TransportOffer, nxt: TransportOffer) -> int:
    if prev.to_city != nxt.from_city:
        return 10_000
    if prev.to_station and prev.to_station == nxt.from_station:
        if prev.mode==nxt.mode=='train':return 30
        from app.domain.door_to_door import checkin_minutes,deboard_minutes
        return deboard_minutes(prev.mode)+checkin_minutes(nxt.mode)
    pair = {prev.mode, nxt.mode}
    if pair == {"train"}:
        return 60
    if pair == {"flight"}:
        return 120
    if pair == {"flight", "train"}:
        if prev.fact_type == nxt.fact_type == FactType.FIXTURE:
            from app.tools.fixtures import fixture_connection_minutes

            fixture_minutes = fixture_connection_minutes(prev, nxt)
            if fixture_minutes is not None:
                return fixture_minutes
        return 150
    return 180


class UnconfiguredTransportProvider:
    mode = "unconfigured"
    fixture = False

    def search(self, direction: str, req: TripRequirements) -> list[TransportOffer]:
        raise ToolError(
            "transport_not_configured",
            f"尚未配置 {req.origin_city}↔{req.destination_city} 的真实交通服务，未查询班次或票价",
        )


class FixtureTransportProvider:
    mode = "fixture"
    fixture = True

    def search(self, direction: str, req: TripRequirements) -> list[TransportOffer]:
        from app.tools.fixtures import FIXTURE_DESTINATION_CITY, FIXTURE_ORIGIN_CITY

        if req.origin_city != FIXTURE_ORIGIN_CITY or req.destination_city != FIXTURE_DESTINATION_CITY:
            raise ToolError(
                "fixture_route_unavailable",
                f"离线演示只提供哈尔滨↔杭州的固定班次，{req.origin_city}↔{req.destination_city} 需配置真实交通数据源",
            )
        offers = fixture_transport_offers(direction, req)
        if not offers:
            raise ToolError("fixture_no_offers", "离线演示没有可用的固定班次")
        return offers


class TransportService:
    def __init__(self, settings: Settings, runtime: RunContext, amap: Any = None) -> None:
        self.settings = settings
        self.runtime = runtime
        self.amap = amap
        mode = settings.effective_transport_provider
        if mode in {"mcp", "mcp-unconfigured"}:
            # 配置了 mcp 但缺 URL 时也必须显式失败，不能静默退回 fixture
            from app.tools.journey_search import JourneySearchProvider
            self.provider: Any = JourneySearchProvider(settings, MCPTransportProvider(settings), runtime=runtime)
        elif settings.offline_demo:
            self.provider = FixtureTransportProvider()
        else:
            self.provider = UnconfiguredTransportProvider()
        self.plan_mode = mode

    def search(
        self,
        req: TripRequirements,
        direction: str,
        *,
        filters: TransportFilters | None = None,
        report: list[dict[str, Any]] | None = None,
    ) -> tuple[TransportPlan, list[Evidence]]:
        """查询一个方向并筛出可行方案。

        `filters` 来自已确认的长期限制（例如"不坐夜班""只坐高铁"）。筛选在**本层**
        完成而不是交给模型：候选被排除的原因与具体班次会被写进 `report`，供工作流
        回答"这条记忆到底改了什么"。`report` 是调用方传入的收集器，不改变返回结构。
        """
        evidence: list[Evidence] = []
        self.runtime.repo.save_transport_candidates(self.runtime.trip_id,direction,self.runtime.run_id,req,[],[])
        purchased = next((t for t in req.purchased if t.direction == direction), None)
        if purchased:
            option = self._purchased_option(req, purchased, direction)
            # 锁定只表示不能自动换票，不代表可以跳过限制；冲突时保留原票并停止推荐。
            violations = transport_constraint_violations(option, req, filters)
            for rule, message in violations:
                option.rejection_reasons.append(message)
                self._report(report, rule, [segment.code for segment in option.segments], "已购票冲突，保留原票等待用户处理")
            if violations:
                option.feasible = False
            ev = self._option_evidence(option, req, direction, source_name="用户提供的已购票")
            evidence.append(ev)
            plan = TransportPlan(
                direction=direction,  # type: ignore[arg-type]
                options=[] if violations else [option],
                rejected=[option] if violations else [],
                recommended_id=None if violations else option.id,
                provider_mode="purchased",
                fixture=False,
                note="已购票直接锁定，不再查询同方向候选报价；已购金额只计一次。",
            )
            if violations:
                plan.failures.append({"direction": direction, "code": "purchased_ticket_constraint_conflict",
                                      "message": "已购票与适用限制冲突：" + "；".join(message for _, message in violations)})
            self.runtime.repo.save_transport_candidates(self.runtime.trip_id,direction,self.runtime.run_id,req,[option],[])
            return plan, evidence

        from app.tools.adapters import create_transport_search_tool
        query_req = req.model_copy(deep=True)
        if filters is not None:
            modes = set(req.allowed_modes)
            if filters.allowed_modes is not None:modes &= set(filters.allowed_modes)
            modes -= set(filters.excluded_modes)
            query_req.allowed_modes = [m for m in req.allowed_modes if m in modes]
            if filters.max_transfers is not None:
                query_req.max_transfers = min(req.max_transfers, filters.max_transfers) if req.max_transfers is not None else filters.max_transfers
        result: ToolResult = self.runtime.invoke_tool(
            "transport", create_transport_search_tool(self.provider, lambda: query_req, trip_id=self.runtime.trip_id, runtime=self.runtime), {"direction": direction},
            fact_type=FactType.FIXTURE if self.provider.fixture else FactType.TOOL_FACT,
        )
        plan = TransportPlan(
            direction=direction,  # type: ignore[arg-type]
            provider_mode=self.provider.mode,
            fixture=self.provider.fixture,
            note="离线演示班次，不是实时报价" if self.provider.fixture else "MCP 报价，需在用户确认前刷新",
        )
        if self.provider.mode == "mcp":
            plan.note += "；按实际查询的地点与日期组合直达及中转，覆盖范围和未查询原因见查询记录"
        if isinstance(result.data,dict):
            plan.coverage=result.data.get('coverage') or []
            self.runtime.repo.save_transport_candidates(self.runtime.trip_id,direction,self.runtime.run_id,req,[],plan.coverage)
        if isinstance(result.data, dict):
            for location in result.data.get('rail_location_lookups', []):
                evidence.append(Evidence(kind='rail_location', title=f"{location['query']}铁路城市匹配",
                    summary=f"行政城市 {location['name']}（{location['adcode']}）；供应商查询名 {location['supplier_name']}",
                    status=EvidenceStatus.OK, fact_type=FactType.TOOL_FACT, source_name='高德行政区域',
                    source_url=location['source_url'], retrieved_at=location['retrieved_at'], payload=location))
        if isinstance(result.data,dict):
            for location in result.data.get("location_lookups",[]):
                kind="机场" if location.get("kind")=="airport" else "城市"
                evidence.append(Evidence(kind="aviation_location",title=f"{location['query']}航空地点匹配",
                    summary=f"{kind}：{location['name']}（{location['code']}）；报价查询城市代码 {location['city_code']}",
                    status=EvidenceStatus.OK,fact_type=FactType.TOOL_FACT,
                    source_name="航空地点检索" if location.get("source_url") else "显式部署编码覆盖",
                    source_url=location.get("source_url") or None,payload=location,
                    retrieved_at=location["retrieved_at"],query=location["query"]))
        if not result.ok:
            plan.note = "交通查询未完成，未生成报价或候选班次"
            failure = {
                "direction": direction,
                "code": result.error_code or "transport_query_failed",
                "message": result.error_message or "交通查询失败",
            }
            plan.failures.append(failure)
            if isinstance(result.data, dict):
                plan.failures.extend({"direction": direction, **item} for item in result.data.get("failures", []))
            evidence.append(
                Evidence(
                    trip_id="",
                    kind="transport",
                    title=f"{'去程' if direction == 'outbound' else '返程'}交通查询失败",
                    summary=failure["message"],
                    status=EvidenceStatus.FAILED,
                    fact_type=FactType.UNVERIFIED,
                    source_name=self.provider.mode,
                    failure_code=failure["code"],
                    failure_message=failure["message"],
                    query=f"{req.origin_city}→{req.destination_city} {direction}",
                )
            )
            return plan, evidence

        queried = TransportQueryResult.model_validate(result.data)
        plan.coverage = queried.coverage
        plan.failures.extend({"direction": direction, **failure} for failure in queried.failures)
        offers: list[TransportOffer] = queried.offers
        # 返程按末段到站／落地截止时间检查；低预算或当日铁路不可行时，向前找跨夜列车。
        if direction == 'return' and not self.provider.fixture and 'train' in query_req.allowed_modes and req.start_date and req.end_date:
            feasible = [option for option in self._combine(offers, req, direction,surface_connectors=queried.surface_connectors) if can_plan_option(option, req)]
            from app.domain.costing import accommodation_estimate, spending_standard
            limit = req.budget_limit_group()
            other_reserve = float(accommodation_estimate(req)['amount'] or 0) + req.days * (2 * spending_standard(req)['meal'] * req.group_size + 100)
            return_allowance = max(0, (limit-other_reserve)/2) if limit is not None else None
            if not feasible or (return_allowance is not None and not any(
                    option.group_price is not None and option.group_price <= return_allowance for option in feasible)):
                for offset in range(1, min(2, req.days-1)+1):
                    earlier_req = query_req.model_copy(deep=True)
                    earlier_req.end_date = req.end_date - timedelta(days=offset)
                    earlier_req.allowed_modes = ['train']
                    earlier = self.runtime.invoke_tool('transport', create_transport_search_tool(self.provider,
                        lambda: earlier_req, trip_id=self.runtime.trip_id, runtime=self.runtime), {'direction': direction},
                        fact_type=FactType.TOOL_FACT)
                    if earlier.ok:
                        extra = TransportQueryResult.model_validate(earlier.data)
                        offers.extend(extra.offers)
                        queried.surface_connectors.extend(extra.surface_connectors)
                        plan.coverage.extend(extra.coverage)
                        plan.failures.extend({'direction': direction, **failure} for failure in extra.failures)
                    else:
                        plan.failures.append({'direction': direction, 'code': earlier.error_code or 'transport_query_failed',
                            'message': '提前出发的返程列车查询未完成'})

        queries = [f"{o.code} {o.from_city}→{o.to_city} {o.depart:%Y-%m-%d %H:%M}" for o in offers[:6]]
        plan.queries = queries
        allowed_modes = set(req.allowed_modes or ["flight", "train"])
        if filters is not None and filters.allowed_modes is not None:
            # 记忆限制与需求允许方式取交集：两者都满足才保留。
            allowed_modes &= set(filters.allowed_modes)
        if filters is not None:
            allowed_modes -= set(filters.excluded_modes)
        dropped_modes = [offer for offer in offers if offer.mode not in allowed_modes]
        offers = [offer for offer in offers if offer.mode in allowed_modes]
        if filters is not None and (filters.allowed_modes is not None or filters.excluded_modes) and dropped_modes:
            self._report(
                report, "allowed_modes", [offer.code for offer in dropped_modes], "按记忆限制排除其他交通方式"
            )
            plan.note += f"；已按记忆限制排除 {len(dropped_modes)} 个不符合交通方式的班次"
        if filters is not None and filters.avoid_night:
            night = [offer for offer in offers if violates_night_filter(offer, filters)]
            if night:
                night_ids = {offer.id for offer in night}
                offers = [offer for offer in offers if offer.id not in night_ids]
                self._report(
                    report, "avoid_night", [offer.code for offer in night], "按记忆限制排除夜间班次"
                )
                plan.note += f"；已按记忆限制排除 {len(night)} 个夜间班次"
        if not offers:
            plan.failures.append(
                {
                    "direction": direction,
                    "code": "no_offers_for_modes",
                    "message": (
                        f"没有符合交通方式限制（{'/'.join(sorted(allowed_modes)) or '无'}）的班次"
                        + ("；夜间班次已按记忆限制排除" if filters is not None and filters.avoid_night else "")
                    ),
                }
            )
            evidence.append(
                Evidence(
                    kind="transport",
                    title="交通候选为空",
                    summary=plan.failures[-1]["message"],
                    status=EvidenceStatus.FAILED,
                    fact_type=FactType.UNVERIFIED,
                    source_name=self.provider.mode,
                )
            )
            return plan, evidence

        records = len(offers)
        options = self._combine(offers, req, direction, surface_connectors=queried.surface_connectors)
        if self.combination_truncated:
            plan.coverage.append({'kind':'combination_generation','status':'partial_search',
                'reason':'combination_limit','limit':self.settings.transport_combination_limit})
        if filters is not None and filters.max_transfers is not None:
            # 换乘上限来自记忆（"直达/少换乘"）：标记为不可行并写明原因，
            # 后续统一进入 plan.rejected，仍然对用户可见而不是凭空消失。
            over_limit = [option for option in options if option.transfers > filters.max_transfers]
            for option in over_limit:
                option.feasible = False
                option.blocking.append({"code": "max_transfers", "category": "constraint",
                                        "message": f"换乘 {option.transfers} 次超过上限 {filters.max_transfers} 次"})
                option.rejection_reasons.append(
                    f"记忆限制：换乘 {option.transfers} 次，超过上限 {filters.max_transfers} 次"
                )
            if over_limit:
                self._report(
                    report,
                    "max_transfers",
                    ["/".join(segment.code for segment in option.segments) for option in over_limit],
                    "按记忆限制排除换乘过多的方案",
                )
                plan.note += f"；已按记忆限制排除 {len(over_limit)} 个换乘过多的方案"
        eligible: list[TransportOption] = []
        excluded_by: dict[str, int] = {}
        for option in options:
            # 对组合后的完整方案再检查一次，与已购票共用同一检查器，避免分支绕过。
            for rule, message in transport_constraint_violations(option, req, filters):
                option.feasible = False
                option.blocking.append({"code": rule, "category": "constraint", "message": message})
                if message not in option.rejection_reasons:
                    option.rejection_reasons.append(message)
            blocker = planning_blocker(option, req)
            if blocker is None:
                eligible.append(option)
            else:
                excluded_by[blocker] = excluded_by.get(blocker, 0) + 1
                if blocker == "sold_out":
                    option.blocking.append({"code": "sold_out", "category": "availability",
                                            "message": "余票不足或已售罄，未参与推荐"})
                elif blocker == "price_unavailable":
                    option.blocking.append({"code": "price_unavailable", "category": "price",
                                            "message": "没有可用的成人票面价，无法计入预算比较"})
                elif blocker == "time_infeasible" and not option.blocking:
                    option.blocking.append({"code": "time_infeasible", "category": "time",
                                            "message": "不满足时间条件"})
                plan.rejected.append(option)
        eligible.sort(key=lambda o: (o.group_price is None, not o.price_complete,
                                     o.group_price if o.group_price is not None else 1e12,
                                     o.total_minutes, o.transfers))
        # 同班次不同席别/舱位是不同的使用价值，去重必须保留；只合并真正重复的组合。
        unique: list[TransportOption] = []
        seen: set[tuple] = set()
        for option in eligible:
            identity = tuple((s.mode, s.code, s.depart, s.arrive, s.from_station, s.to_station,
                              s.cabin, s.currency, s.price_per_person) for s in option.segments)
            if identity not in seen:
                unique.append(option)
                seen.add(identity)
        pool = self._prune_pool(unique)
        # 完整候选独立保存；展示上限及计算池剪枝都不能删掉用户可浏览的已查方案。
        self.runtime.repo.save_transport_candidates(self.runtime.trip_id,direction,self.runtime.run_id,
            req,unique,plan.coverage)
        plan.candidates = pool
        plan.options = self._display(pool)
        plan.audit = {
            "direction": direction,
            "records": records,
            "options_built": len(options),
            "invalid_prefixes_pruned": self.combination_pruned,
            "eligible": len(eligible),
            "archived": len(unique),
            "rejected": len(plan.rejected),
            "excluded_by": excluded_by,
            "calculation_pool": len(pool),
            "displayed": len(plan.options),
            "display_cap": self.settings.max_transport_candidates,
            "pool_cap": self.settings.max_transport_pool,
            "rejected_reasons": sorted({item.get("code", "") for option in plan.rejected
                                        for item in option.blocking if item.get("code")})[:12],
        }
        self._report(report, "candidate_layers",
                     [f"{key}:{value}" for key, value in excluded_by.items()],
                     (f"原始记录 {records}，组合 {len(options)}，可规划 {len(eligible)}，"
                      f"计算池 {len(pool)}，展示 {len(plan.options)}"))
        if not plan.options:
            reasons = sorted({reason for option in plan.rejected for reason in option.rejection_reasons})
            codes = {item.get("code") for option in plan.rejected for item in option.blocking}
            plan.failures.append(
                {
                    "direction": direction,
                    "code": "no_feasible_option",
                    "message": ("没有满足条件的方案：" + "；".join(reasons[:5])) if reasons else
                               "查询到的班次都无法进入规划计算：时间不可行、余票不足或缺少票价依据",
                    "detail_codes": sorted(code for code in codes if code),
                }
            )
            evidence.append(
                Evidence(
                    kind="transport",
                    title="无可行交通方案",
                    summary=plan.failures[-1]["message"],
                    status=EvidenceStatus.FAILED,
                    fact_type=FactType.UNVERIFIED,
                    source_name=self.provider.mode,
                )
            )
        else:
            cheapest = plan.options[0]
            fastest = min(plan.options, key=lambda o: (o.total_minutes, o.group_price or 1e12))
            fewest = min(plan.options, key=lambda o: (o.transfers, o.group_price or 1e12))
            for option in plan.options:
                if option.id == cheapest.id:
                    option.tags.append("费用较低" if option.price_complete else "已知票面价较低")
                if option.id == fastest.id:
                    option.tags.append("耗时较短")
                if option.id == fewest.id:
                    option.tags.append("换乘较少")
            plan.recommended_id = cheapest.id
            plan.note += (f"；已查询 {records} 条记录，{len(pool)} 个方案进入组合计算，"
                          f"展示 {len(plan.options)} 个推荐；推荐仅为已查询候选中的较低费用方案，不声称全网最优")
            if any(option.price_status == "fare_only" for option in plan.options):
                plan.note += "；部分候选只有票面价，税费/附加费未确认，只能按估算计入预算"
            if any(not option.bookable for option in plan.options):
                plan.note += "；部分候选仅供时间规划，余票或乘客报价条件尚未完整核实，不代表可按此价购买"
            missing_home = [option for option in plan.options
                            if option.has_gap("intercity_home_transfer_unverified")]
            if missing_home:
                plan.note += "；返程末段为跨城接驳，缺路线依据时不能推算出精确到家时间"

        # 排除组合只需分层计数和有限样例；不得把数万份重复证据塞入模型和检查点。
        plan.rejected=plan.rejected[:self.settings.max_transport_candidates]
        for option in {o.id:o for o in [*plan.options,*plan.candidates]}.values():
            evidence.append(self._option_evidence(option, req, direction))
        return plan, evidence

    def _prune_pool(self, unique: list[TransportOption]) -> list[TransportOption]:
        """计算池剪枝：保留价格、时间、交通方式、席别与换乘上有意义的分层代表。

        展示数量不参与这里的选择；上限只防止组合爆炸，不按前 N 个截断。
        """
        cap = max(self.settings.max_transport_candidates, self.settings.max_transport_pool)
        if len(unique) <= cap:
            return list(unique)
        keep: list[TransportOption] = []
        kept: set[str] = set()

        def add(option: TransportOption | None) -> None:
            if option is not None and option.id not in kept and len(keep) < cap:
                keep.append(option)
                kept.add(option.id)

        # 每档价格分层（把候选按价格分 10 档，各取最短耗时代表），避免只留最便宜的一小段。
        priced = [option for option in unique if option.group_price is not None]
        if priced:
            low, high = priced[0].group_price, priced[-1].group_price
            span = max(1.0, float(high) - float(low))
            buckets: dict[int, tuple[TransportOption, int]] = {}
            for option in priced:
                index = min(9, int((float(option.group_price) - float(low)) / span * 10))
                current = buckets.get(index)
                if current is None or option.total_minutes < current[0].total_minutes:
                    buckets[index] = (option, index)
            for index in sorted(buckets):
                add(buckets[index][0])
        for mode in ("flight", "train", "bus"):
            add(next((option for option in unique if any(s.mode == mode for s in option.segments)), None))
        add(unique[0])
        add(min(unique, key=lambda o: (o.total_minutes, o.transfers)))
        add(min(unique, key=lambda o: (o.transfers, o.total_minutes)))
        # 略高票价的同站换乘可能省掉昂贵的跨站接驳，不能被低票价异站组合挤掉。
        add(min(unique, key=lambda o: (station_change_count(o),
            o.group_price if o.group_price is not None else float('inf'), o.total_minutes)))
        # 同一班次在不同辖区车站上车的接入代价不同，不能仅按班次号留下郊县低票价。
        station_pairs=set()
        for option in sorted(unique, key=lambda o: (station_change_count(o),
                o.group_price if o.group_price is not None else float('inf'), o.total_minutes)):
            pair=(option.segments[0].from_station,option.segments[-1].to_station)
            if pair not in station_pairs:
                add(option)
                station_pairs.add(pair)
        # 每个班次至少一个席别代表；剩余额度按价格顺序补齐，但不让单个班次占满。
        seen_code: set[str] = set()
        for option in unique:
            code = "|".join(segment.code for segment in option.segments)
            if code in seen_code:
                continue
            seen_code.add(code)
            add(option)
        for option in unique:
            add(option)
        return keep

    def _display(self, pool: list[TransportOption]) -> list[TransportOption]:
        """展示候选：覆盖费用/耗时/换乘/交通方式，同班次最多两个差异明显的席别。"""
        cap = self.settings.max_transport_candidates
        chosen: list[TransportOption] = []
        chosen_ids: set[str] = set()
        per_code: dict[str, list[TransportOption]] = {}

        def add(option: TransportOption | None) -> None:
            if option is None or option.id in chosen_ids or len(chosen) >= cap:
                return
            code = "|".join(segment.code for segment in option.segments)
            existing = per_code.setdefault(code, [])
            if len(existing) >= 2:
                return
            if existing:
                # 同班次第二席别只有价格差异明显（>=1.5 倍）才单独展示，避免硬座挤掉卧铺展示位。
                prices = [item.group_price for item in existing + [option] if item.group_price is not None]
                if len(prices) < 2 or max(prices) < min(prices) * 1.5:
                    return
            chosen.append(option)
            chosen_ids.add(option.id)
            existing.append(option)

        if pool:
            add(pool[0])
            add(min(pool, key=lambda o: (o.total_minutes, o.group_price or 1e12)))
            add(min(pool, key=lambda o: (o.transfers, o.group_price or 1e12)))
        for mode in ("flight", "train", "bus"):
            add(next((option for option in pool if any(s.mode == mode for s in option.segments)), None))
        for option in pool:
            if len(chosen) >= cap:
                break
            add(option)
        return chosen

    @staticmethod
    def _report(report: list[dict[str, Any]] | None, rule: str, codes: list[str], detail: str) -> None:
        """把一次筛选动作写入调用方的收集器；codes 去重并截断，避免事件膨胀。"""
        if report is None:
            return
        unique = list(dict.fromkeys(code for code in codes if code))
        report.append({"rule": rule, "count": len(unique), "codes": unique[:8], "detail": detail})

    def _combine(self, offers: list[TransportOffer], req: TripRequirements, direction: str, *, surface_connectors=None) -> list[TransportOption]:
        options: list[TransportOption] = []
        origin = req.origin_city if direction == "outbound" else req.destination_city
        target = req.destination_city if direction == "outbound" else req.origin_city
        limit = req.max_transfers if req.max_transfers is not None else self.settings.transport_search_max_transfers
        by_city = {}
        for offer in offers:
            by_city.setdefault(offer.from_city, []).append(offer)
        for choices in by_city.values():
            choices.sort(key=lambda o:(o.depart,o.mode,o.code,o.cabin))
        self.combination_truncated = False
        self.combination_pruned = 0
        allowed_hubs = {name.strip().removesuffix('市') for name in req.hubs}
        same = lambda a,b: a.strip().removesuffix('市') == b.strip().removesuffix('市')
        connectors = [link for link in (surface_connectors or [])
                      if same(link.requested_city,origin if link.side=='origin' else target)]
        def append(path, origin_link=None, destination_link=None):
            option=self._build_option(path,req,direction,origin_connector=origin_link,destination_connector=destination_link)
            if option:options.append(option)
            if len(options)>=self.settings.transport_combination_limit:self.combination_truncated=True
        def walk(city,path,visited,origin_link=None):
            if self.combination_truncated:return
            if path and city == target:
                append(path,origin_link)
                return
            if path:
                for link in connectors:
                    if link.side=='destination' and link.via_city==city and path[-1].id in link.offer_ids:
                        append(path,origin_link,link)
            if len(path)>=limit+1:return
            for offer in by_city.get(city,[]):
                if offer.to_city in visited:continue
                if not path and origin_link and offer.id not in origin_link.offer_ids:continue
                if path and path[-1].arrive>=offer.depart:continue
                if not path and offer.to_city!=target and direction=='outbound' and req.earliest_departure and offer.depart<req.earliest_departure:
                    self.combination_pruned+=1
                    continue
                if path and (offer.depart-path[-1].arrive).total_seconds()<_min_connection(path[-1],offer)*60:
                    self.combination_pruned+=1
                    continue
                if offer.to_city!=target and any(s.availability_status=='sold_out' or
                        (s.seats_available is not None and s.seats_available<req.travelers.paying) for s in [*path,offer]):
                    self.combination_pruned+=1
                    continue
                if allowed_hubs and offer.to_city!=target and offer.to_city.removesuffix('市') not in allowed_hubs:continue
                walk(offer.to_city,[*path,offer],visited|{offer.to_city},origin_link)
                if self.combination_truncated:break
        walk(origin,[],{origin})
        for link in connectors:
            if link.side=='origin':walk(link.via_city,[],{origin,link.via_city},link)
        # 同一组班次可能被 multiple 路径重复生成，按班次组合去重
        dedup: dict[tuple, TransportOption] = {}
        for option in options:
            # 同班次不同日期、站点、席别或价格是不同候选，不能只按班次号合并。
            key = (tuple((segment.mode, segment.code, segment.depart, segment.arrive, segment.from_station, segment.to_station,
                         segment.cabin, segment.currency, segment.price_per_person) for segment in option.segments),
                   option.origin_connector.via_city if option.origin_connector else '',
                   option.destination_connector.via_city if option.destination_connector else '')
            if key not in dedup:
                dedup[key] = option
        return list(dedup.values())

    def _build_option(
        self,
        segments: list[TransportOffer],
        req: TripRequirements,
        direction: str,
        *,
        transfers: dict[str, TransferPlan] | None = None,
        origin_connector=None, destination_connector=None,
    ) -> TransportOption | None:
        if not segments:
            return None
        if len(segments) - 1 > (req.max_transfers if req.max_transfers is not None else self.settings.transport_search_max_transfers):
            return None
        paying = req.travelers.paying
        group_size = max(1, req.travelers.total)
        rejection: list[str] = []
        blocking: list[dict[str, str]] = []

        def reject(code: str, category: str, message: str) -> None:
            rejection.append(message)
            blocking.append({"code": code, "category": category, "message": message})

        for prev, nxt in zip(segments, segments[1:]):
            minimum = _min_connection(prev, nxt)
            gap = int((nxt.depart - prev.arrive).total_seconds() // 60)
            if gap < minimum:
                reject("connection_too_short", "time",
                       f"{prev.code}→{nxt.code} 换乘 {gap} 分钟，少于最低 {minimum} 分钟")
        prices = [segment.price_per_person for segment in segments]
        # 外部成人价不能乘儿童/婴儿人数；未验证的币种和价格口径不进入全组人民币预算。
        basis_known = all(not segment.quote_provider or segment.quote_price_basis == "adult" for segment in segments)
        group_supported = basis_known and (not any(segment.quote_provider for segment in segments) or
                                           (req.travelers.children == 0 and req.travelers.infants == 0))
        group_price = (None if not group_supported or any(p is None for p in prices)
                       or any(segment.currency != "CNY" for segment in segments)
                       else float(sum(Decimal(str(p)) for p in prices) * paying))
        price_complete = group_supported and all(segment.price_complete for segment in segments)
        # 票价已知但税费/附加费未确认 → fare_only；完全未知 → unknown。未知不当 0 元。
        price_status = ("unknown" if group_price is None else
                        "complete" if price_complete else "fare_only")
        if any(link and link.leg.cost_estimate is None for link in (origin_connector,destination_connector)):
            price_complete = False
            if price_status == 'complete':price_status = 'fare_only'
        seats_known = all(segment.seats_available is not None for segment in segments)
        seats_enough = seats_known and all((segment.seats_available or 0) >= paying for segment in segments)
        any_sold_out=any(s.availability_status=='sold_out' or (s.seats_available is not None and s.seats_available<paying) for s in segments)
        availability_status = ("sold_out" if any_sold_out
                               else "available" if (seats_enough and all(
                                   segment.availability_status == "available" for segment in segments))
                               else "unknown")
        availability_note = ""
        if not seats_known:
            availability_note = "余票未知，不能确认可按此价格购买"
        elif not seats_enough:
            availability_note = f"余票不足 {paying} 人"
        if price_status == "fare_only":
            availability_note += ("；" if availability_note else "") + "报价缺少税费或附加费，只按票面价估算"
        elif price_status == "unknown":
            availability_note += ("；" if availability_note else "") + "没有成人票面价，不能计入总预算"

        transfers = dict(transfers or {})
        for link,key in ((origin_connector,'home_to_station' if direction=='outbound' else 'hotel_to_station'),
                         (destination_connector,'station_to_hotel' if direction=='outbound' else 'station_to_home')):
            if link:
                transfers.setdefault(key,TransferPlan(minutes=link.leg.minutes,mode=link.leg.mode,verified=True,
                    cross_city=True,reference_point=True,cost=float(link.leg.cost_estimate or 0),evidence_id=link.evidence_id,
                    note='；'.join(link.leg.instructions)))
        from app.domain.door_to_door import checkin_minutes, deboard_minutes
        for index, (previous, following) in enumerate(zip(segments, segments[1:]), 1):
            route = transfers.get(f"connection_{index}")
            if route and route.usable:
                needed = route.minutes + deboard_minutes(previous.mode) + checkin_minutes(following.mode)
                if (following.depart - previous.arrive).total_seconds() < needed * 60:
                    reject("connection_route_too_short", "time", "真实站间路线加进出站缓冲超过换乘间隔")
        first, last = segments[0], segments[-1]
        from app.domain.door_to_door import deboard_minutes, checkin_minutes
        arrival_at_city = last.arrive + timedelta(minutes=deboard_minutes(last.mode)+destination_connector.leg.minutes) if destination_connector else last.arrive
        if origin_connector and req.start_date and (first.depart-timedelta(minutes=checkin_minutes(first.mode)+origin_connector.leg.minutes)).date()<req.start_date:
            reject('surface_departure_date','time','异地枢纽接入需要在旅行日期之前出发')
        if direction == "outbound":
            timeline = outbound_timeline(
                segments,
                access=transfers.get("home_to_station"),
                to_hotel=transfers.get("station_to_hotel"),
                connections=transfers,
            )
            leave_home, arrive_hotel = timeline.leave_home, timeline.arrive_hotel
            leave_hotel = arrive_home = None
            total_minutes = timeline.total_minutes
            if first.depart and req.earliest_departure and first.depart < req.earliest_departure:
                reject("earliest_departure", "time",
                       f"首段班次 {first.depart:%H:%M} 出发，早于最早出发时间 {req.earliest_departure:%H:%M}")
            if arrive_hotel and req.hotel.booked and req.start_date and arrive_hotel.date() > req.start_date:
                reject("hotel_checkin_day", "time", "跨日到达，第一天无法按需求日期入住")
            if (arrive_hotel and req.hotel.booked and req.start_date
                    and arrive_hotel.date() == req.start_date and arrive_hotel.hour >= 23):
                reject("arrive_midnight", "time", "到达酒店已接近午夜，第一天没有可用游玩时间")
            if req.end_date and arrival_at_city.date() > req.end_date:
                reject("arrive_after_end", "time", "到达目的地已超过本次旅行日期")
        else:
            timeline = return_timeline(
                segments,
                from_hotel=transfers.get("hotel_to_station"),
                home=transfers.get("station_to_home") or TransferPlan(cross_city=bool(last.to_city and last.to_city != req.origin_city)),
                connections=transfers,
            )
            leave_hotel, arrive_home = timeline.leave_hotel, timeline.arrive_home
            leave_home = arrive_hotel = None
            total_minutes = timeline.total_minutes
            if req.latest_return and arrival_at_city > req.latest_return:
                reject("latest_return", "time",
                       f"末段班次 {arrival_at_city:%m-%d %H:%M} 完成末段到站／落地或城市接入，晚于最晚返回时间 {req.latest_return:%m-%d %H:%M}")
            if req.end_date and arrival_at_city.date() > req.end_date:
                reject("arrive_after_end", "time", "末段到站／落地日期超过本次旅行的返程日期")
            if leave_hotel and req.hotel.booked and leave_hotel.time() < time(6, 0):
                reject("early_hotel_departure", "time", f"需 {leave_hotel:%H:%M} 离开酒店，过早")

        time_feasible = not rejection
        bookable = (time_feasible and availability_status == "available" and seats_enough
                    and price_status == "complete" and group_price is not None)
        option = TransportOption(
            search_version='national_station_v2',
            direction=direction,  # type: ignore[arg-type]
            segments=segments,
            group_price=group_price,
            price_is_estimate=True,
            price_complete=price_complete,
            price_status=price_status,  # type: ignore[arg-type]
            bookable=bookable,
            availability_status=availability_status,  # type: ignore[arg-type]
            availability_note=availability_note,
            origin_connector=origin_connector, destination_connector=destination_connector,
            total_minutes=total_minutes,
            transfers=max(0, len(segments) - 1),
            leave_home=leave_home,
            arrive_hotel=arrive_hotel,
            leave_hotel=leave_hotel,
            arrive_home=arrive_home,
            door_to_door=timeline.steps,  # type: ignore[arg-type]
            verification_pending=timeline.pending,
            home_arrival_estimated=timeline.home_arrival_estimated,
            hotel_checkin_confirmed=timeline.hotel_checkin_confirmed,
            time_feasible=time_feasible,
            blocking=blocking,
            feasible=not rejection,
            rejection_reasons=rejection,
            fixture=all(segment.fact_type == FactType.FIXTURE for segment in segments),
        )
        if len(segments)>1 and not all(segment.through_ticket for segment in segments):
            option.bookable=False
            option.availability_note+=('；' if option.availability_note else '')+'各段独立报价；换乘、航站楼及联程保障需另行确认'
        for index,(previous,following) in enumerate(zip(segments,segments[1:]),1):
            route=transfers.get(f'connection_{index}')
            if not option.fixture and (previous.to_station!=following.from_station or not previous.to_station) and not (
                    route and route.verified and route.usable):
                option.verification_pending.append({'code':'connection_route_unverified','severity':'warning',
                    'message':'换乘仅通过最低时间筛选，尚需核验实际站间路线与费用','connection':index})
                option.bookable=False
        if group_size:
            option.note = f"{group_size} 人合计；单人报价 × {paying} 名计费乘客" if option.price_is_estimate else ""
        return option

    def refine_doors(self, option: TransportOption, req: TripRequirements) -> TransportOption:
        """补查已选方案的末段接驳，用真实路线重算门到门时间。

        只对最终选中的两程做有限次数查询，不按每个候选都调用地图；跨城到站时
        若路线距离明显超过市内范围，会保留 `cross_city` 标记并说明参考点。
        """
        if option is None or not option.segments or self.amap is None or self.runtime is None:
            return option
        try:
            if option.direction == "outbound":
                first, last = option.segments[0], option.segments[-1]
                access = self._query_transfer(
                    home=None, station=first.from_station, station_city=first.from_city,
                    target=req.home_location, target_city=req.origin_city, reverse=True,group_size=req.group_size,station_mode=first.mode)
                to_hotel = self._query_transfer(
                    home=None, station=last.to_station, station_city=last.to_city,
                    target=req.hotel.location, target_city=req.destination_city, reverse=False,group_size=req.group_size,station_mode=last.mode)
                transfers = {"home_to_station": access, "station_to_hotel": to_hotel}
            else:
                first, last = option.segments[0], option.segments[-1]
                from_hotel = self._query_transfer(
                    home=None, station=first.from_station, station_city=first.from_city,
                    target=req.hotel.location, target_city=req.destination_city, reverse=True,group_size=req.group_size,station_mode=first.mode)
                home = self._query_transfer(
                    home=None, station=last.to_station, station_city=last.to_city,
                    target=req.home_location, target_city=req.origin_city, reverse=False,
                    cross_city=bool(last.to_city and last.to_city != req.origin_city),group_size=req.group_size,station_mode=last.mode)
                transfers = {"hotel_to_station": from_hotel, "station_to_home": home}
            for index, (previous, following) in enumerate(zip(option.segments, option.segments[1:]), 1):
                if previous.to_station and following.from_station and previous.to_station != following.from_station:
                    transfers[f"connection_{index}"] = self._query_transfer(
                        home=None, station=previous.to_station, station_city=previous.to_city,
                        target=GeoPoint(name=following.from_station), target_city=following.from_city,
                        reverse=False,target_is_station=True,group_size=req.group_size,station_mode=previous.mode,target_mode=following.mode)
            transfers = {key: value for key, value in transfers.items() if value is not None}
            if not transfers:
                return option
            refined = self._build_option(option.segments, req, option.direction, transfers=transfers, origin_connector=option.origin_connector, destination_connector=option.destination_connector)
            if refined is None:
                return option
            # 保持选项身份稳定，推荐/证据/行程引用都按同一个 id 对应。
            refined.id = option.id
            refined.evidence_id = option.evidence_id
            refined.tags = list(dict.fromkeys([*option.tags, "末段接驳已补查"]))
            if self.runtime is not None:
                self.runtime.event(
                    "transport", "door_refined",
                    f"{'去程' if option.direction == 'outbound' else '返程'}末段接驳已尝试按路线重算",
                    payload={"pending": refined.verification_pending},
                )
            return refined
        except ToolError:
            return option

    def _query_transfer(self, *, home, station: str, station_city: str, target: GeoPoint | None,
                        target_city: str, reverse: bool, cross_city: bool = False,target_is_station: bool = False,group_size:int=1,station_mode:str|None=None,target_mode:str|None=None) -> TransferPlan | None:
        """一次末段路线查询；失败返回 None，由门到门逻辑标记为估算或缺失。"""
        if not station:
            return None
        from app.tools.adapters import create_transfer_route_tool

        tool = create_transfer_route_tool(
            self.amap, trip_id=self.runtime.trip_id, station=station, station_city=station_city,
            target=target, target_city=target_city, reverse=reverse,
            target_is_station=target_is_station,group_size=group_size,station_mode=station_mode,target_mode=target_mode,
        )
        try:
            call = self.runtime.invoke_tool("transport", tool, {})
        except ToolError as exc:
            return TransferPlan(cross_city=cross_city, failure_reason=exc.code, note="接驳路线查询失败")
        if not call.ok or not isinstance(call.data, dict):
            return TransferPlan(cross_city=cross_city, failure_reason=call.error_code or "route_failed", note="接驳路线查询失败")
        try:
            leg = RouteLeg.model_validate(call.data["leg"])
        except Exception:
            return TransferPlan(cross_city=cross_city, failure_reason="route_invalid", note="接驳路线结果不可用")
        distance = float(leg.distance_km or 0)
        reference = bool(call.data.get("reference_point"))
        # 30 公里以上视为跨城/远郊；不能再用市内接驳的默认耗时兜底。
        cross_city = cross_city or distance >= 30
        note = (f"高德路线 {distance:g} 公里，" + ("按出发城市参考点估算" if reference else "按给定地址"))
        if cross_city:
            note += "；该段已超出市内范围"
        if leg.cost_estimate is None:
            note += "；路线费用未知，费用未计入"
        evidence = Evidence(trip_id=self.runtime.trip_id, kind="route", title=f"接驳：{leg.from_name}→{leg.to_name}",
                            summary=note, source_name=call.source_name, source_url=call.source_url,
                            fact_type=call.fact_type, retrieved_at=call.queried_at,
                            valid_until=call.queried_at + timedelta(minutes=30),
                            payload={"leg": leg.model_dump(mode="json"), "reference_point": reference})
        self.runtime.repo.save_evidence([evidence])
        return TransferPlan(minutes=leg.minutes, mode="taxi", verified=True, cross_city=cross_city,
                            reference_point=reference, note=note, cost=leg.cost_estimate or 0,
                            evidence_id=evidence.id)

    def _transfer_targets(self, option: TransportOption, req: TripRequirements) -> dict[str, dict[str, Any]]:
        """服务端绑定实际班次站点，含跨站换乘；不把需求城市名当作实际落地点。"""
        first,last=option.segments[0],option.segments[-1]
        if option.direction=='outbound':
            targets={
                'home_to_station':dict(station=first.from_station,station_mode=first.mode,station_city=first.from_city,target=req.home_location,target_city=req.origin_city,reverse=True),
                'station_to_hotel':dict(station=last.to_station,station_mode=last.mode,station_city=last.to_city,target=req.hotel.location,target_city=req.destination_city,reverse=False)}
        else:
            targets={
                'hotel_to_station':dict(station=first.from_station,station_mode=first.mode,station_city=first.from_city,target=req.hotel.location,target_city=req.destination_city,reverse=True),
                'station_to_home':dict(station=last.to_station,station_mode=last.mode,station_city=last.to_city,target=req.home_location,target_city=req.origin_city,reverse=False)}
        for index,(previous,following) in enumerate(zip(option.segments,option.segments[1:]),1):
            if previous.to_station!=following.from_station or not previous.to_station:
                targets[f'connection_{index}']=dict(station=previous.to_station,station_city=previous.to_city,station_mode=previous.mode,
                    target=GeoPoint(name=following.from_station),target_city=following.from_city,reverse=False,target_is_station=True,target_mode=following.mode)
        for spec in targets.values():spec['group_size']=req.group_size
        return targets

    @staticmethod
    def transfer_plan_from_observation(data: dict[str, Any]) -> TransferPlan | None:
        """把工具循环的 observation 转成接驳依据；缺字段就返回 None，不猜。"""
        if not isinstance(data, dict) or not isinstance(data.get("leg"), dict):
            return None
        try:
            leg = RouteLeg.model_validate(data["leg"])
        except Exception:
            return None
        distance = float(leg.distance_km or 0)
        reference = bool(data.get("reference_point"))
        note = f"高德路线 {distance:g} 公里，" + ("按城市参考点估算" if reference else "按给定地址")
        if distance >= 30:
            note += "；该段已超出市内范围"
        return TransferPlan(minutes=leg.minutes, mode="taxi", verified=True, cross_city=distance >= 30,
                            reference_point=reference, note=note, cost=leg.cost_estimate or 0)

    def react_refine(self, option: TransportOption, req: TripRequirements, llm=None) -> TransportOption:
        """返工阶段：让模型决定是否补查末段接驳，代码执行并把 observation 写回时间。

        只能调用服务端已绑定的这一段接驳工具；模型无法改写起终点、日期或人数。
        """
        from app.agents.react import ReactBudget, run_react
        from app.tools.adapters import create_transfer_route_tool

        if option is None or not option.segments or self.amap is None or self.runtime is None:
            return option
        if llm is None or not getattr(llm, "available", False):
            return option
        targets = {key: value for key, value in self._transfer_targets(option, req).items() if value.get("station")}
        if not targets:
            return option
        tools = {f"transfer_{key}": create_transfer_route_tool(
            self.amap, trip_id=self.runtime.trip_id, **spec) for key, spec in targets.items()}
        goals = "；".join(f"补查{key}段接驳耗时" for key in targets)
        react = run_react(
            llm=llm, runtime=self.runtime, agent="repair", prompt_name="repair_react",
            goal=goals, mode="补查门到门末段接驳",
            tools=tools,
            hard_constraints={"origin_city": req.origin_city, "destination_city": req.destination_city,
                              "latest_return": req.latest_return.isoformat() if req.latest_return else None,
                              "earliest_departure": req.earliest_departure.isoformat() if req.earliest_departure else None,
                              "must_not_change": ["日期", "预算", "目的地", "最晚返回（到站／落地）时间", "固定安排"]},
            budget=ReactBudget(max_rounds=2, max_tool_calls=2, max_seconds=40.0),
            seed={"missing_transfers": list(targets), "direction": option.direction,
                  "current_pending": option.verification_pending},
        )
        plans: dict[str, TransferPlan] = {}
        for observation in react.observations:
            if not observation.ok:
                continue
            plan = self.transfer_plan_from_observation(observation.data)
            if plan is not None:
                plans[observation.tool.replace("transfer_", "", 1)] = plan
        if not plans:
            return option
        refined = self._build_option(option.segments, req, option.direction, transfers=plans, origin_connector=option.origin_connector, destination_connector=option.destination_connector)
        if refined is None:
            return option
        refined.id = option.id
        refined.evidence_id = option.evidence_id
        refined.tags = list(dict.fromkeys([*option.tags, "工具循环补查接驳"]))
        self.runtime.event("repair", "transfer_refined",
                           f"工具循环补查了 {len(plans)} 段接驳", payload={"segments": list(plans)})
        return refined

    def _purchased_option(self, req: TripRequirements, ticket: PurchasedTicket, direction: str) -> TransportOption:
        offer = TransportOffer(
            direction=direction,  # type: ignore[arg-type]
            mode=ticket.mode,
            code=ticket.code or "已购票",
            from_city=req.origin_city if direction == "outbound" else req.destination_city,
            from_station=ticket.from_station,
            to_city=req.destination_city if direction == "outbound" else req.origin_city,
            to_station=ticket.to_station,
            depart=ticket.depart,
            arrive=ticket.arrive,
            price_per_person=None,
            price_complete=ticket.price_complete,
            seats_available=req.travelers.paying,
            source_name="用户提供的已购票",
            fact_type=FactType.USER_DOCUMENT,
            note="已购票，锁定，不参与候选报价比较",
        )
        timeline = (outbound_timeline([offer]) if direction == "outbound" else return_timeline([offer]))
        rejection: list[str] = []
        if direction == "outbound":
            leave_home = timeline.leave_home
            arrive_hotel = timeline.arrive_hotel
            leave_hotel = arrive_home = None
            total_minutes = timeline.total_minutes
            if req.earliest_departure and offer.depart < req.earliest_departure:
                rejection.append("已购票的出发时间早于需求的最早可出发时间，请用户确认")
        else:
            leave_hotel = timeline.leave_hotel
            arrive_home = timeline.arrive_home
            leave_home = arrive_hotel = None
            total_minutes = timeline.total_minutes
            if req.latest_return and offer.arrive > req.latest_return:
                rejection.append("已购票到站／落地时间晚于最晚返回时间，请用户确认")
        price_status = ("complete" if ticket.price_complete and ticket.price_total is not None
                        else "fare_only" if ticket.price_total is not None else "unknown")
        return TransportOption(
            direction=direction,  # type: ignore[arg-type]
            segments=[offer],
            group_price=ticket.price_total,
            price_is_estimate=False,
            price_complete=ticket.price_complete,
            price_status=price_status,  # type: ignore[arg-type]
            bookable=True,
            availability_status="available",
            availability_note="已购票，金额只计一次",
            total_minutes=total_minutes,
            transfers=0,
            leave_home=leave_home,
            arrive_hotel=arrive_hotel,
            leave_hotel=leave_hotel,
            arrive_home=arrive_home,
            door_to_door=timeline.steps,  # type: ignore[arg-type]
            verification_pending=timeline.pending,
            home_arrival_estimated=timeline.home_arrival_estimated,
            hotel_checkin_confirmed=timeline.hotel_checkin_confirmed,
            time_feasible=not rejection,
            blocking=[{"code": "purchased_conflict", "category": "time", "message": item} for item in rejection],
            feasible=not rejection,
            rejection_reasons=rejection,
            tags=["已购票"],
            note="用户已购票，锁定",
        )

    def _option_evidence(
        self,
        option: TransportOption,
        req: TripRequirements,
        direction: str,
        *,
        source_name: str | None = None,
    ) -> Evidence:
        option.evidence_id = new_id("ev")
        first = option.segments[0]
        source = source_name or first.source_name or self.provider.mode
        price_text = f"¥{option.group_price:.0f}（{req.travelers.total} 人合计）" if option.group_price is not None else "价格不完整"
        summary = (
            f"{'去程' if direction == 'outbound' else '返程'}：{first.from_city}→{option.segments[-1].to_city}，"
            f"{price_text}，班次全程约 {option.intercity_minutes // 60} 小时 {option.intercity_minutes % 60} 分，"
            f"换乘 {option.transfers} 次"
        )
        fact_type = FactType.FIXTURE if option.fixture else (
            FactType.USER_DOCUMENT if option.segments[0].fact_type == FactType.USER_DOCUMENT else FactType.TOOL_FACT
        )
        return Evidence(
            id=option.evidence_id,
            kind="transport",
            title=option.label,
            summary=summary,
            status=EvidenceStatus.OK,
            fact_type=fact_type,
            source_name=source,
            source_url=first.source_url,
            retrieved_at=first.retrieved_at,
            valid_until=min((value for segment in option.segments for value in
                (segment.supplier_valid_until,) if value is not None), default=None),
            payload={
                "direction": direction,
                "option": option.model_dump(mode="json"),
                "quote_time": first.retrieved_at.isoformat(),
                "price_note": "用于方案估算；达到 refresh_after 后须在确认前刷新，不能保证旧价可购买",
                "price_complete": option.price_complete,
                "bookable": option.bookable,
                "self_transfer": option.transfers > 0,
                "note": option.note,
            },
        )
