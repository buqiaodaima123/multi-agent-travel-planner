"""规划 Agent：生成行程草案或指定日期的修改草案，不直接写正式行程。

真实模式使用 LLM 结构化输出；离线演示使用规则式规划器（明确标记）。
两种模式都只使用资料 Agent 提供的景点和证据，并保留系统固定的交通/酒店条目。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.agents.base import LLMClient
from app.agents.research import ResearchResult
from app.places.bridge import enrich_research, public_day, planning_day
from app.config import Settings
from app.domain.models import (
    DayPlan,
    Evidence,
    FactType,
    GeoPoint,
    ItemType,
    ItineraryItem,
    Pace,
    PoiInfo,
    TransportOption,
    TripRequirements,
    new_id,
)
from app.errors import ModelOutputError
from app.domain.policies import effective_sights_limit
from app.domain.costing import planning_cost_guidance, spending_standard
from app.tools.base import RunContext
from app.tools.fixtures import FIXTURE_DESTINATION_CITY, RESTAURANTS
from app.tools.transport_service import estimate_leg

class PlanItemOut(BaseModel):
    type: Literal["sight", "meal", "rest", "hotel", "transfer", "transport"]
    # 文本字段给显式上限：旅行条目是结构数据，不是散文。没有上限时模型会把
    # notes/cost_note 写成整段说明，5 天紧凑行程就能把输出预留写满（实测 16k tokens）。
    title: str = Field(max_length=60)
    start: datetime
    end: datetime
    location: GeoPoint | None = None
    cost: float = Field(default=0.0, ge=0, allow_inf_nan=False,
                        description="本条活动全组人民币费用，非人均；共享费用只计一次，不含系统单独计入的酒店和跨城票")
    cost_note: str = Field(default="", max_length=120,
                           description="说明计费单位、人数及估算/缺项；未知费用的 0 只代表未计入，不能声称免费")
    evidence_ids: list[str] = Field(default_factory=list)
    fact_type: FactType = FactType.MODEL_ESTIMATE
    locked: bool = False
    notes: str = Field(default="", max_length=300)


class PlanDayOut(BaseModel):
    day_index: int
    date: date
    title: str = Field(default="", max_length=60)
    items: list[PlanItemOut] = Field(default_factory=list)


class PlanOut(BaseModel):
    """成功与业务拒绝共用一个明确契约，不能同时返回错误和看似可用的行程。"""

    summary: str = Field(default="", max_length=400,
                         description="草案摘要或无法完成的说明；不声称已保存或已核验全部事实")
    days: list[PlanDayOut] = Field(default_factory=list, description="成功时返回目标日期的安排；失败时必须为空数组")
    error: str | None = Field(default=None, max_length=200,
                              description="成功为 null；资料不足或约束无法满足时为非空原因，适用于初次规划和修改")

    @model_validator(mode="after")
    def consistent_outcome(self) -> "PlanOut":
        """语义格式错误也进入统一修复机制，避免程序只因 error='' 就误当成功。"""
        if self.error is not None and (not self.error.strip() or self.days):
            raise ValueError("失败必须提供非空 error 且 days=[]")
        if self.error is None and not self.days:
            raise ValueError("成功必须提供目标 days；无法规划时请返回 error")
        return self


@dataclass
class PlannerResult:
    days: list[DayPlan]
    summary: str = ""
    mode: str = "offline_rule"
    warnings: list[str] = field(default_factory=list)


class PlannerAgent:
    def __init__(self, settings: Settings, llm: LLMClient) -> None:
        self.settings = settings
        self.llm = llm

    def plan(
        self,
        *,
        req: TripRequirements,
        research: ResearchResult,
        outbound: TransportOption,
        inbound: TransportOption,
        windows: dict[int, tuple[datetime, datetime]],
        base_days: list[DayPlan] | None,
        scope_day_indexes: list[int] | None,
        instruction: str,
        runtime: RunContext,
        previous_issues: list[dict[str, Any]] | None = None,
        memory_context: dict[str, Any] | None = None,
        max_sights_per_day: int | None = None,
        memory_effects: dict[str, Any] | None = None,
        current_request: str = "",
        base_version_id: str | None = None,
    ) -> PlannerResult:
        """生成草案。

        `max_sights_per_day` 来自记忆里的硬限制（节奏/行动便利），由工作流翻译成具体数字；
        传入后覆盖按节奏推导的默认上限，并作为结构化字段交给模型——不要求模型自己从
        一段自然语言里推断"轻松等于几个景点"。
        """
        # 研究完成到规划/返工之间可能发生发布撤回或来源到期，必须重读，而不是信检查点。
        enrich_research(req, runtime, research)
        public_evidence = [item for item in research.evidence if item.kind == "place_info"
                           or (item.kind == "poi" and item.payload.get("public_place_id"))]
        if public_evidence:
            runtime.repo.save_evidence(public_evidence)
        if self.settings.offline_demo:
            return self._offline_plan(
                req=req,
                research=research,
                outbound=outbound,
                inbound=inbound,
                windows=windows,
                base_days=base_days,
                scope_day_indexes=scope_day_indexes,
                instruction=instruction,
                runtime=runtime,
                previous_issues=previous_issues,
                max_sights_per_day=max_sights_per_day,
            )
        return self._llm_plan(
            req=req,
            research=research,
            outbound=outbound,
            inbound=inbound,
            windows=windows,
            base_days=base_days,
            scope_day_indexes=scope_day_indexes,
            instruction=instruction,
            runtime=runtime,
            previous_issues=previous_issues,
            memory_context=memory_context,
            max_sights_per_day=max_sights_per_day,
            memory_effects=memory_effects,
            current_request=current_request,
            base_version_id=base_version_id,
        )

    # ---------------------------------------------------------------- offline
    def _offline_plan(
        self,
        *,
        req: TripRequirements,
        research: ResearchResult,
        outbound: TransportOption,
        inbound: TransportOption,
        windows: dict[int, tuple[datetime, datetime]],
        base_days: list[DayPlan] | None,
        scope_day_indexes: list[int] | None,
        instruction: str,
        runtime: RunContext,
        previous_issues: list[dict[str, Any]] | None = None,
        max_sights_per_day: int | None = None,
    ) -> PlannerResult:
        if not research.pois:
            raise ModelOutputError(
                "资料 Agent 没有提供任何可用景点，离线规则规划器不会用占位景点补造行程",
                code="insufficient_evidence",
                status_code=409,
            )
        scope = set(scope_day_indexes or [])
        revision = base_days is not None and bool(scope)
        non_target = {day.day_index: day.model_copy(deep=True) for day in base_days or [] if day.day_index not in scope}
        used = {
            item.title
            for day in non_target.values()
            for item in day.items
            if item.type == ItemType.SIGHT
        }
        guidance = planning_cost_guidance(req, outbound, inbound)
        ranked = self._rank_pois(req, research.pois, guidance=guidance)
        indoor_only = any(token in instruction for token in ("室内", "下雨", "雨天", "避雨"))
        total_days = req.days
        result_days: list[DayPlan] = []
        route_evidence_id = next(
            (ev.id for ev in research.evidence if ev.kind == "route" and ev.status.value == "ok"), ""
        )
        for index in range(total_days):
            if revision and index not in scope:
                result_days.append(non_target[index])
                continue
            current_date = req.start_date + timedelta(days=index) if req.start_date else date.today()
            window = windows.get(index)
            if not window:
                raise ModelOutputError(f"第 {index + 1} 天缺少可游玩时间窗，无法规划", code="missing_window")
            day = self._offline_day(
                req=req,
                research=research,
                ranked=ranked,
                used=used,
                index=index,
                current_date=current_date,
                window=window,
                outbound=outbound,
                inbound=inbound,
                route_evidence_id=route_evidence_id,
                indoor_only=indoor_only,
                runtime=runtime,
                max_sights_per_day=max_sights_per_day,
            )
            result_days.append(day)
        summary = self._summary(req, result_days, revision, instruction)
        return PlannerResult(days=result_days, summary=summary, mode="offline_rule")

    def _offline_day(
        self,
        *,
        req: TripRequirements,
        research: ResearchResult,
        ranked: list[PoiInfo],
        used: set[str],
        index: int,
        current_date: date,
        window: tuple[datetime, datetime],
        outbound: TransportOption,
        inbound: TransportOption,
        route_evidence_id: str,
        indoor_only: bool,
        runtime: RunContext,
        max_sights_per_day: int | None = None,
    ) -> DayPlan:
        window_start, window_end = window
        items: list[ItineraryItem] = self._system_items(
            req, outbound, inbound, window, index, current_date
        )
        cursor = window_start
        current_point = req.hotel.location or GeoPoint(name=req.hotel.name or "住宿位置待确定")
        lunch_done = False
        dinner_done = False
        max_sights = effective_sights_limit(req.pace.value, max_sights_per_day)
        sights_added = 0
        local_used: set[str] = set()

        def lunch(dt_cursor: datetime) -> None:
            nonlocal cursor, lunch_done
            start = max(dt_cursor, datetime.combine(current_date, time(11, 0)))
            end = start + timedelta(minutes=45)
            if end > window_end - timedelta(minutes=5):
                lunch_done = True
                return
            items.append(self._meal(req, index, current_date, "午餐", start, end))
            cursor = end
            lunch_done = True

        def dinner(dt_cursor: datetime) -> None:
            nonlocal cursor, dinner_done
            start = max(dt_cursor, datetime.combine(current_date, time(17, 30)))
            end = start + timedelta(minutes=60)
            if end > window_end + timedelta(minutes=1):
                dinner_done = True
                return
            items.append(self._meal(req, index, current_date, "晚餐", start, end))
            cursor = end
            dinner_done = True

        attempts = 0
        while sights_added < max_sights and attempts < 12:
            attempts += 1
            candidate = self._next_poi(
                ranked,
                used | local_used,
                current_point,
                cursor,
                window_end,
                current_date,
                indoor_only,
                research.routes,
            )
            if candidate is None:
                break
            poi, travel_minutes, travel_cost, start, end = candidate

            if travel_minutes >= 10:
                items.append(
                    ItineraryItem(
                        type=ItemType.TRANSFER,
                        title=f"打车前往{poi.name}",
                        start=cursor,
                        end=cursor + timedelta(minutes=travel_minutes),
                        location=poi.location,
                        cost=round(travel_cost or 0, 2),
                        cost_note="市内接驳估算，不是可下单报价",
                        evidence_ids=[route_evidence_id] if route_evidence_id else [],
                        fact_type=FactType.MODEL_ESTIMATE,
                    )
                )
            items.append(self._sight_item(req, current_date, poi, start, end))
            local_used.add(poi.name)
            used.add(poi.name)
            cursor = end
            current_point = poi.location or current_point
            sights_added += 1
            if (
                not lunch_done
                and cursor >= datetime.combine(current_date, time(11, 0))
                and cursor < datetime.combine(current_date, time(14, 30))
                and window_end - cursor >= timedelta(minutes=45)
            ):
                lunch(cursor)
            if (
                not dinner_done
                and cursor >= datetime.combine(current_date, time(17, 0))
                and cursor < datetime.combine(current_date, time(20, 0))
                and window_end - cursor >= timedelta(minutes=60)
            ):
                dinner(cursor)

        if not lunch_done and cursor < datetime.combine(current_date, time(14, 30)) and cursor >= datetime.combine(current_date, time(11, 0)):
            if window_end - cursor >= timedelta(minutes=60):
                lunch(cursor)
        if not dinner_done and cursor < datetime.combine(current_date, time(20, 0)):
            if window_end - max(cursor, datetime.combine(current_date, time(17, 30))) >= timedelta(minutes=60):
                dinner(cursor)

        items.sort(key=lambda item: item.start)
        title = self._day_title(index, req, items)
        return DayPlan(
            date=current_date,
            day_index=index,
            title=title,
            items=items,
            window_start=window_start,
            window_end=window_end,
            notes="离线规则规划：仅用于演示状态流，不是真实攻略结论。",
        )

    def _next_poi(
        self,
        ranked: list[PoiInfo],
        used: set[str],
        current_point: GeoPoint,
        cursor: datetime,
        window_end: datetime,
        current_date: date,
        indoor_only: bool,
        routes: dict[str, dict[str, Any]],
    ) -> tuple[PoiInfo, int, float, datetime, datetime] | None:
        for poi in ranked:
            if poi.name in used or not poi.location:
                continue
            if indoor_only and not poi.indoor:
                continue
            daily = public_day(poi, current_date)
            if daily and (daily["opening"]["status"] == "closed" or daily["reservation_deadline_passed"]):
                continue
            if not daily and current_date.weekday() in poi.closed_weekdays:
                continue
            travel_minutes, travel_cost = self._route(routes, current_point.name, poi.name)
            open_dt, close_dt = self._open_close(poi, current_date)
            start = max(cursor + timedelta(minutes=travel_minutes), open_dt)
            duration = max(30, min(poi.suggested_minutes or 90, 180))
            end = start + timedelta(minutes=duration)
            if daily and daily["opening"]["status"] == "open":
                # 地点时区区间转换成项目的北京时间朴素时间，保留午休缺口和跨午夜日期。
                from app.places.planning import choose_interval
                selected = choose_interval(daily["opening"]["intervals"], cursor + timedelta(minutes=travel_minutes), duration)
                if selected is None:
                    continue
                start, end = selected
            if close_dt and end > close_dt:
                continue
            if end > window_end - timedelta(minutes=5):
                continue
            return poi, travel_minutes, travel_cost, start, end
        return None

    def _sight_item(self, req: TripRequirements, current_date: date, poi: PoiInfo, start: datetime, end: datetime) -> ItineraryItem:
        from app.domain.costing import ticket_reserve
        reserve = ticket_reserve(req)
        daily = public_day(poi, current_date)
        if daily:
            amount = daily["ticket_group_minor"]
            return ItineraryItem(type=ItemType.SIGHT, title=poi.name, start=start, end=end, location=poi.location,
                cost=amount / 100 if amount is not None else reserve["amount"],
                cost_note="已审核适用票种按各类人数合计（人民币）" if amount is not None else reserve["note"],
                evidence_ids=[poi.evidence_id, daily["evidence_id"]], fact_type=FactType(daily["fact_type"]) if amount is not None else FactType.MODEL_ESTIMATE,
                notes=f"公共事实按 {current_date} 解析；预约={daily['reservation_status']}；临行前需复核来源")
        ticket_known = poi.ticket_price is not None
        cost = float(poi.ticket_price) * max(1, req.group_size) if ticket_known else reserve["amount"]
        note = poi.reservation_note or ("预约规则未核验" if poi.reservation == "unknown" else "")
        return ItineraryItem(
            type=ItemType.SIGHT,
            title=poi.name,
            start=start,
            end=end,
            location=poi.location,
            cost=round(cost, 2),
            cost_note=("门票按人数合计" if ticket_known else reserve["note"]),
            evidence_ids=[poi.evidence_id] if poi.evidence_id else [],
            fact_type=poi.fact_type if ticket_known else FactType.MODEL_ESTIMATE,
            notes=note,
        )

    def _meal(self, req: TripRequirements, day_index: int, current_date: date, label: str, start: datetime, end: datetime) -> ItineraryItem:
        restaurant = (
            RESTAURANTS[(day_index + (0 if label == "午餐" else 1)) % len(RESTAURANTS)]
            if self.settings.offline_demo and req.destination_city == FIXTURE_DESTINATION_CITY
            else {"name": "餐厅待选择", "cost_per_person": 75}
        )
        rate = spending_standard(req)["meal"]
        cost = float(rate) * max(1, req.group_size)
        return ItineraryItem(
            type=ItemType.MEAL,
            title=f"{label}：{restaurant['name']}",
            start=start,
            end=end,
            cost=round(cost, 2),
            cost_note=f"人均每餐 ¥{rate} × {req.group_size} 人估算",
            fact_type=FactType.MODEL_ESTIMATE,
            notes="餐饮为估算，不是实时菜单价格",
        )

    def _system_items(
        self,
        req: TripRequirements,
        outbound: TransportOption,
        inbound: TransportOption,
        window: tuple[datetime, datetime],
        index: int,
        current_date: date,
    ) -> list[ItineraryItem]:
        """系统固定条目：直接消费交通选项的统一门到门步骤。

        这里不再重新按方式常量估算接驳或提前量，否则模型重写后再插入的条目会和
        选项里的时间不一致（历史 bug：家→车站刚好在发车时刻结束）。没有步骤的
        旧检查点按同一算法重建，仍走一个入口。
        """
        from app.domain.door_to_door import outbound_timeline, return_timeline
        from app.domain.models import DoorStep

        steps: list[tuple[TransportOption, DoorStep]] = []
        for option in (outbound, inbound):
            if not option or not option.segments:
                continue
            entries = option.door_to_door
            if not entries:
                rebuilt = (outbound_timeline(option.segments) if option.direction == "outbound"
                           else return_timeline(option.segments))
                entries = [DoorStep.model_validate(step) for step in rebuilt.steps]
            steps.extend((option, step) for step in entries)

        items: list[ItineraryItem] = []
        for option, step in steps:
            main = step.kind == "main"
            hotel = step.kind == "hotel"
            if main:
                title = ("去程：" if option.direction == "outbound" else "返程：") + " + ".join(
                    segment.code for segment in option.segments)
                item_type = ItemType.TRANSPORT
                cost, cost_note = 0.0, "交通费用已在交通预算中单独计入"
                notes = f"{option.transfers} 次换乘；门到门约 {option.total_minutes // 60} 小时 {option.total_minutes % 60} 分"
                if option.price_status == "fare_only":
                    notes += "；只有票面价，税费/附加费未确认"
                elif option.price_status == "unknown":
                    notes += "；缺少成人票面价，费用未计入"
                evidence_ids = [option.evidence_id] if option.evidence_id else []
                location = GeoPoint(name=option.segments[-1].to_station, lat=None, lon=None)
                fact_type = step.fact_type
                locked = "已购票" in option.tags
            elif hotel:
                item_type = ItemType.HOTEL
                if req.hotel.name:
                    title = f"入住{req.hotel.name}"
                else:
                    title = step.label
                cost, cost_note = 0.0, "住宿费用已在预算中单独计入"
                notes = ("用户已订酒店，锁定" if req.hotel.booked else req.hotel.note)
                if step.note:
                    notes = (notes + "；" if notes else "") + step.note
                evidence_ids = []
                location = req.hotel.location
                fact_type = FactType.USER_DOCUMENT if req.hotel.booked else FactType.MODEL_ESTIMATE
                locked = req.hotel.booked
            else:
                item_type = ItemType.TRANSFER
                title = step.label
                # 站间换乘/候车不套用市内接驳费用；没有查询就不把 0 元当作已计入。
                inter_station = step.kind == "transfer" and "换乘" in step.label
                verified_route = step.fact_type == FactType.TOOL_FACT
                if step.kind in {"checkin", "deboard"} or (inter_station and not verified_route):
                    cost = 0.0
                else:
                    cost = step.cost if verified_route else step.cost or (80.0 if step.mode == "flight" else 40.0)
                cost_note = ("路线费用估算，计入当地交通" if verified_route else
                             "站间换乘未查询，费用未计入" if inter_station and "费用未计入" in step.note else
                             "接驳估算，计入当地交通" if step.kind in {"access", "transfer"}
                             else "站内缓冲，无额外费用")
                notes = step.note
                evidence_ids = [step.evidence_id] if step.evidence_id else []
                location = None
                fact_type = step.fact_type
                locked = False
            item = ItineraryItem(
                type=item_type,
                title=title,
                start=step.start,
                end=step.end,
                location=location,
                cost=round(float(cost), 2),
                cost_note=cost_note,
                evidence_ids=evidence_ids,
                fact_type=fact_type,
                locked=locked,
                system=True,
                notes=notes,
            )
            if item.type == ItemType.TRANSPORT:
                start = max(item.start, datetime.combine(current_date, time.min))
                end = min(item.end, datetime.combine(current_date + timedelta(days=1), time.min))
                if end > start:
                    item.notes += f"；全段 {item.start:%m-%d %H:%M} 至 {item.end:%m-%d %H:%M}"
                    item.start, item.end = start, end
                    items.append(item)
            elif item.start.date() == current_date:
                items.append(item)
        return items

    # ---------------------------------------------------------------- LLM
    def _llm_plan(
        self,
        *,
        req: TripRequirements,
        research: ResearchResult,
        outbound: TransportOption,
        inbound: TransportOption,
        windows: dict[int, tuple[datetime, datetime]],
        base_days: list[DayPlan] | None,
        scope_day_indexes: list[int] | None,
        instruction: str,
        runtime: RunContext,
        previous_issues: list[dict[str, Any]] | None = None,
        memory_context: dict[str, Any] | None = None,
        max_sights_per_day: int | None = None,
        memory_effects: dict[str, Any] | None = None,
        current_request: str = "",
        base_version_id: str | None = None,
    ) -> PlannerResult:
        if not self.llm.available:
            raise ModelOutputError("LLM 未配置，无法调用规划 Agent", code="llm_not_configured", status_code=409)
        scope = sorted(scope_day_indexes or [])
        payload = {
            "current_request": current_request,
            "base_version_id": base_version_id,
            "requirements": req.model_dump(mode="json"),
            "candidate_pois": [
                {
                    **poi.model_dump(mode="json", exclude={"public_days"}),
                    "public_days": {day: planning_day(data) for day, data in poi.public_days.items()
                                    if not scope or (req.start_date and (date.fromisoformat(day) - req.start_date).days in scope)},
                    # 票价单价为候选来源字段，统一全员按该价估算，不推断儿童/婴儿优惠。
                    "ticket_cost_group": round(poi.ticket_price * max(1, req.group_size), 2) if poi.ticket_price is not None and not poi.public_place_id else None,
                    "evidence_id": poi.evidence_id,
                    "location": poi.location.model_dump(mode="json") if poi.location else None,
                }
                for poi in research.pois
            ],
            "weather": [day.model_dump(mode="json") for day in research.weather
                        if not scope or (req.start_date and (day.date - req.start_date).days in scope)],
            "travel_times": [
                {"from": key.split("|")[0], "to": key.split("|")[1], **value}
                for key, value in research.routes.items()
            ],
            "windows": [
                {
                    "day_index": index,
                    "date": req.start_date + timedelta(days=index) if req.start_date else None,
                    "start": start.isoformat(),
                    "end": end.isoformat(),
                }
                for index, (start, end) in sorted(windows.items())
                if not scope or index in scope
            ],
            "selected_transport": {
                "outbound": outbound.model_dump(mode="json"),
                "return": inbound.model_dump(mode="json"),
            },
            "budget_limit_group": req.budget_limit_group(),
            "budget_scope": req.budget_scope.value,
            "group_size": req.group_size,
            "meal_estimate_per_person": spending_standard(req)["meal"],
            "candidate_restaurants": [p.model_dump(mode="json") for p in research.restaurants],
            "budget_guidance": planning_cost_guidance(req, outbound, inbound),
            "cost_currency": "CNY",
            "cost_scope": "group",
            # 保留来源、版本和适用理由；提示词只允许使用已确认适用的两条通路。
            "memory_context": memory_context or {},
            # 记忆硬限制翻译出的结构化数字与影响点：给出数字而不是让模型从自然语言里推断。
            "max_sights_per_day": effective_sights_limit(req.pace.value, max_sights_per_day),
            "memory_effects": memory_effects or {},
            "mode": "revision" if base_days is not None else "initial",
            "scope_day_indexes": scope,
            "instruction": instruction,
            "base_itinerary": [
                day.model_dump(mode="json")
                for day in (base_days or [])
                if not scope or day.day_index in scope
            ],
            "previous_issues": previous_issues or [],
            "locked_items": [
                item.model_dump(mode="json")
                for day in (base_days or [])
                for item in day.items
                if item.locked
            ],
            "documents": [
                {
                    "evidence_id": ev.id,
                    "document_id": ev.payload.get("document_id"),
                    "document_version": ev.payload.get("document_version", 1),
                    "fact_type": ev.fact_type.value,
                    "source_url": ev.source_url,
                    "citation": ev.citation,
                    "text": ev.payload.get("text", ""),
                    "stale": ev.stale,
                }
                for ev in research.evidence
                if ev.kind == "document"
            ],
        }
        # 局部修改统一使用专项提示词，继承基础规划规则并补充范围约束。
        # 任务选择只由是否存在基础行程决定，不再按提示词版本切换业务行为。
        prompt_task = "revision" if base_days is not None else "planner"
        output = self.llm.invoke_json(
            agent="planner",
            prompt_name=prompt_task,
            payload=payload,
            schema=PlanOut,
        )
        limit=req.budget_limit_group()
        if output.error and '预算' in output.error and limit is not None and payload['budget_guidance']['base_cost_reserve']>limit:
            # 超支要进入预算返工，不能在尚未构造可核验候选时直接截断整个闭环。
            baseline={**payload,'budget_baseline_instruction':
                '预算预留已超上限。请先生成最小待优化草案，保留锁定项、必要用餐和明确必去地点；'
                '只用已查候选，不改预算、日期或消费标准，不声称满足预算。预算差额交代码与预算工具循环核验。'}
            output=self.llm.invoke_json(agent='planner',prompt_name=prompt_task,payload=baseline,schema=PlanOut)
        if output.error:
            raise ModelOutputError(f"规划 Agent 报告无法生成：{output.error}", code="planner_refused")
        warnings: list[str] = []
        produced: dict[int, PlanDayOut] = {}
        for day in output.days:
            if day.day_index in produced:
                raise ModelOutputError(f"规划 Agent 重复输出第 {day.day_index + 1} 天", code="duplicate_day")
            produced[day.day_index] = day
        target_indexes = scope if base_days is not None else list(range(req.days))
        missing = [index for index in target_indexes if index not in produced]
        if missing:
            raise ModelOutputError(
                f"规划 Agent 缺少第 {[index + 1 for index in missing]} 天的安排",
                code="planner_incomplete",
            )
        days_by_index: dict[int, DayPlan] = {}
        for index in target_indexes:
            out_day = produced[index]
            if not req.start_date:
                raise ModelOutputError("缺少出发日期，无法校验规划结果", code="missing_date")
            expected_date = req.start_date + timedelta(days=index)
            if out_day.date != expected_date:
                raise ModelOutputError(
                    f"规划 Agent 第 {index + 1} 天日期为 {out_day.date}，应为 {expected_date}",
                    code="planner_date_mismatch",
                )
            window = windows.get(index)
            if not window:
                raise ModelOutputError(f"第 {index + 1} 天缺少时间窗", code="missing_window")
            items: list[ItineraryItem] = []
            for item in out_day.items:
                if window[0] >= window[1]:
                    warnings.append("交通日没有游玩窗口，忽略模型额外活动")
                    continue
                if (item.type == "transfer" and index == req.days - 1 and inbound.leave_hotel
                        and item.start >= inbound.leave_hotel):
                    warnings.append("返程离店后的接驳由系统固定安排，忽略模型重复接驳")
                    continue
                if item.type in {"transport", "hotel"}:
                    warnings.append(f"已忽略模型输出的系统固定条目：{item.title}")
                    continue
                cost, cost_note = self._model_item_cost(item, req, research, base_days)
                if item.type=="meal" and not item.locked and research.restaurants:
                    restaurant=next((p for p in research.restaurants if p.name in item.title),research.restaurants[(index+len(items))%len(research.restaurants)])
                    label="午餐" if item.start.hour<16 else "晚餐"
                    item.title=f"{label}：{restaurant.name}"
                    item.location=restaurant.location
                    item.evidence_ids=list(dict.fromkeys([*item.evidence_ids,restaurant.evidence_id]))
                    item.notes=(item.notes+"；餐厅位置已查询，营业情况与菜单价格出发前核对").strip("；")
                    cost_note = cost_note.replace("餐厅待选择", "餐厅位置已查询，餐费按消费标准预留")
                if item.type == "sight":
                    referenced = [poi for poi in research.pois if poi.evidence_id in item.evidence_ids]
                    if len(referenced) == 1:
                        daily = public_day(referenced[0], item.start.date())
                        already_locked = any(old.locked and old.type.value == item.type and old.title == item.title
                            and old.start == item.start and old.end == item.end for day in (base_days or []) for old in day.items)
                        if daily and not already_locked:
                            # 来源引用由代码补齐，模型不能用另一日期或另一人数的证据替代。
                            item.evidence_ids = list(dict.fromkeys([*item.evidence_ids, daily["evidence_id"]]))
                # 本版未接入菜单报价核验，普通餐饮统一为估算；引用景点或路线不能升级成餐价事实。
                actual_locked = any(old.locked and old.title == item.title and old.start == item.start and old.end == item.end
                                    and old.type.value == item.type for day in (base_days or []) for old in day.items)
                fact_type = FactType.MODEL_ESTIMATE if item.type == "meal" and not actual_locked else item.fact_type
                if item.type == "sight" and not actual_locked and len(referenced) == 1 and referenced[0].public_place_id:
                    fact_type = FactType(public_day(referenced[0], item.start.date())["fact_type"])
                if item.type == "sight" and not actual_locked and "门票估算预留" in cost_note:
                    fact_type = FactType.MODEL_ESTIMATE
                items.append(
                    ItineraryItem(
                        id=new_id("it"),
                        type=ItemType(item.type),
                        title=item.title,
                        start=item.start,
                        end=item.end,
                        location=item.location,
                        cost=cost,
                        cost_note=cost_note,
                        evidence_ids=list(dict.fromkeys(item.evidence_ids)),
                        fact_type=fact_type,
                        locked=item.locked,
                        notes=item.notes,
                    )
                )
            system_items = self._system_items(
                req,
                outbound,
                inbound,
                window,
                index,
                expected_date,
            )
            # 系统条目不可被模型覆盖；若时间冲突留给确定性核验报告
            items.extend(system_items)
            items.sort(key=lambda item: item.start)
            days_by_index[index] = DayPlan(
                date=expected_date,
                day_index=index,
                title=out_day.title or f"第 {index + 1} 天",
                items=items,
                window_start=window[0],
                window_end=window[1],
            )
        if base_days is not None:
            merged: list[DayPlan] = []
            for base_day in base_days:
                if base_day.day_index in days_by_index:
                    merged.append(days_by_index[base_day.day_index])
                else:
                    merged.append(base_day.model_copy(deep=True))
            result_days = merged
        else:
            result_days = [days_by_index[index] for index in range(req.days)]
        return PlannerResult(
            days=result_days,
            summary=output.summary or "LLM 生成的行程草案",
            mode="llm",
            warnings=warnings,
        )

    def _model_item_cost(
        self, item: PlanItemOut, req: TripRequirements, research: ResearchResult,
        base_days: list[DayPlan] | None,
    ) -> tuple[float, str]:
        """已知单价由代码算全组费用；模型只为缺乏确定计价依据的活动提供显式估算。

        实际锁定条目的原金额必须保留，不能因候选票价更新而擅改。普通景点按唯一
        候选证据关联，金额乘全组人数一次；优惠未核验时不猜优惠。无餐厅证据的餐饮
        用输入中声明的统一估算。交通共享费用已是全组金额，不能再乘人数。
        """
        locked = [old for day in (base_days or []) for old in day.items if old.locked
                  and old.type.value == item.type and old.title == item.title
                  and old.start == item.start and old.end == item.end]
        if len(locked) == 1:
            return locked[0].cost, locked[0].cost_note
        if item.type == "sight":
            from app.domain.costing import ticket_reserve
            reserve = ticket_reserve(req)
            pois = [poi for poi in research.pois if poi.evidence_id and poi.evidence_id in item.evidence_ids]
            if len(pois) != 1:
                raise ModelOutputError("景点必须引用唯一的本次候选证据，不能确定其计价依据", code="planner_poi_reference_invalid")
            price = pois[0].ticket_price
            daily = public_day(pois[0], item.start.date())
            if daily:
                amount = daily["ticket_group_minor"]
                return (amount / 100, "已审核适用票种按各类人数合计（人民币）") if amount is not None else (reserve["amount"], reserve["note"])
            if price is None:
                return reserve["amount"], reserve["note"]
            return round(price * max(1, req.group_size), 2), f"单价 ¥{price:g} × {req.group_size} 人估算；优惠规则未核验"
        if item.type == "meal":
            rate = spending_standard(req)["meal"]
            total = rate * max(1, req.group_size)
            return float(total), f"人均 ¥{rate} × {req.group_size} 人估算，餐厅待选择"
        return float(item.cost), item.cost_note

    # ---------------------------------------------------------------- helpers
    def _rank_pois(self, req: TripRequirements, pois: list[PoiInfo], *, guidance=None) -> list[PoiInfo]:
        """有上限时优先在活动额度内匹配兴趣；估算模式按兴趣和评分推荐，不追求花满预算。"""
        available = (guidance or {}).get("activities_available")
        allowance = available / max(1, req.days * effective_sights_limit(req.pace.value, None)) if available is not None else None
        def score(poi: PoiInfo):
            """未知票价不当作免费，预算压力下优先有明确低价依据的候选。"""
            match = 1 if any(
                interest in poi.category or poi.category in interest for interest in req.interests
            ) else 0
            if allowance is not None:
                cost = poi.ticket_price * req.group_size if poi.ticket_price is not None else None
                affordable = cost is not None and cost <= allowance
                return (int(affordable), match, poi.rating or 0.0)
            return (match, poi.rating or 0.0)

        return sorted(pois, key=score, reverse=True)

    def _route(
        self, routes: dict[str, dict[str, Any]], from_name: str, to_name: str
    ) -> tuple[int, float]:
        entry = routes.get(f"{from_name}|{to_name}")
        if entry:
            minutes = int(entry.get("minutes") or 0)
            cost = float(entry.get("cost") or 0)
            if minutes:
                return minutes, cost
        return 20, 35.0

    def _open_close(self, poi: PoiInfo, current_date: date) -> tuple[datetime, datetime | None]:
        open_dt = datetime.combine(current_date, time(0, 0))
        close_dt: datetime | None = datetime.combine(current_date, time(23, 59))
        try:
            if poi.open_time:
                open_dt = datetime.combine(current_date, time.fromisoformat(poi.open_time))
            if poi.close_time:
                close_dt = datetime.combine(current_date, time.fromisoformat(poi.close_time))
        except ValueError:
            pass
        return open_dt, close_dt

    def _summary(
        self, req: TripRequirements, days: list[DayPlan], revision: bool, instruction: str
    ) -> str:
        label = "修改草案" if revision else "行程草案"
        return (
            f"{label}：{req.origin_city}→{req.destination_city}，{req.days} 天，{req.group_size} 人。"
            + (f"修改要求：{instruction}。" if instruction else "")
        )

    def _day_title(self, index: int, req: TripRequirements, items: list[ItineraryItem]) -> str:
        sights = [item.title for item in items if item.type == ItemType.SIGHT]
        if sights:
            return f"第 {index + 1} 天：" + "、".join(sights[:2])
        return f"第 {index + 1} 天"
