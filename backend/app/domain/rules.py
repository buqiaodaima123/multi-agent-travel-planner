"""确定性规则。

设计约定：金额求和、日期一致性、时间重叠、锁定项不变、修改范围和版本匹配
由这里或存储层的确定性代码检查，Agent 不负责这些计算。
"""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from typing import Any, Iterable

from app.domain.models import (
    BudgetScope,
    ChangeSummary,
    ChangedItem,
    DayDiff,
    DayPlan,
    Evidence,
    FactType,
    FieldChange,
    ItemType,
    ItineraryItem,
    Severity,
    TransportOption,
    TripRequirements,
    ValidationIssue,
)


WINDOW_EXEMPT_TYPES = {ItemType.TRANSPORT, ItemType.TRANSFER, ItemType.HOTEL, ItemType.REST}
WINDOW_CHECK_TYPES = {ItemType.SIGHT}
DEFAULT_DAY_START = time(9, 0)
DEFAULT_DAY_END_RELAXED = time(20, 30)
DEFAULT_DAY_END_BALANCED = time(21, 30)
MEAL_EARLIEST = time(7, 0)
MEAL_LATEST = time(22, 0)


def _issue(
    code: str,
    severity: Severity,
    message: str,
    *,
    day_index: int | None = None,
    item_id: str | None = None,
    evidence_ids: list[str] | None = None,
    fixable: bool = False,
    suggestion: str = "",
    source: str = "rule",
    category: str | None = None,
    owner: str | None = None,
    evidence_state: str | None = None,
    requires_user_decision: bool | None = None,
) -> ValidationIssue:
    from app.domain.issues import ROUTING

    spec = ROUTING.get(code)
    values = {"category": "content", "owner": "planner", "evidence_state": "proven",
              "requires_user_decision": False}
    if spec:
        values.update(zip(("category", "owner", "evidence_state", "requires_user_decision"), spec))
    for name, override in (("category", category), ("owner", owner),
                           ("evidence_state", evidence_state),
                           ("requires_user_decision", requires_user_decision)):
        if override is not None:
            values[name] = override
    return ValidationIssue(
        code=code,
        severity=severity,
        message=message,
        day_index=day_index,
        item_id=item_id,
        evidence_ids=evidence_ids or [],
        fixable=fixable,
        suggestion=suggestion,
        source=source,  # type: ignore[arg-type]
        **values,  # type: ignore[arg-type]
    )


def check_requirements(req: TripRequirements) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for missing in req.required_missing():
        if missing.field in {"origin_city", "destination_city"}:
            continue
        issues.append(
            _issue(
                "requirements_missing",
                Severity.ERROR,
                f"缺少必要需求：{missing.label}",
                suggestion=missing.question,
                fixable=True,
            )
        )
    if req.start_date and req.end_date:
        if req.end_date < req.start_date:
            issues.append(
                _issue(
                    "date_inconsistent",
                    Severity.ERROR,
                    "返程日期早于出发日期",
                    fixable=True,
                )
            )
        elif req.days > 14:
            issues.append(
                _issue(
                    "date_range_too_long",
                    Severity.WARNING,
                    "本次旅行超过 14 天，第一版仅按候选资料做粗略规划",
                )
            )
        if req.duration_days and req.duration_days != req.days:
            issues.append(
                _issue(
                    "date_duration_mismatch",
                    Severity.ERROR,
                    f"需求写的是 {req.duration_days} 天，但出发/返程日期跨 {req.days} 天",
                    fixable=True,
                )
            )
    if req.earliest_departure and req.start_date:
        if req.earliest_departure.date() != req.start_date:
            issues.append(
                _issue(
                    "earliest_departure_date_mismatch",
                    Severity.ERROR,
                    "最早出发时间不在出发日期当天",
                    fixable=True,
                )
            )
    if req.latest_return and req.end_date:
        if req.latest_return.date() != req.end_date:
            issues.append(
                _issue(
                    "latest_return_date_mismatch",
                    Severity.ERROR,
                    "最晚返回（到站／落地）时间不在返程日期当天",
                    fixable=True,
                )
            )
    if req.earliest_departure and req.latest_return and req.latest_return <= req.earliest_departure:
        issues.append(
            _issue(
                "time_window_invalid",
                Severity.ERROR,
                "最晚返回（到站／落地）时间必须晚于最早出发时间",
                fixable=True,
            )
        )
    if req.budget_scope == BudgetScope.PER_PERSON and req.budget is not None:
        issues.append(
            _issue(
                "budget_scope_per_person",
                Severity.INFO,
                f"预算按人均 ¥{req.budget:.0f} 计算，全员上限为 ¥{req.budget * max(1, req.group_size):.0f}",
            )
        )
    return issues


def default_day_end(pace_value: str) -> time:
    return DEFAULT_DAY_END_RELAXED if pace_value == "relaxed" else DEFAULT_DAY_END_BALANCED


def compute_playable_windows(
    req: TripRequirements,
    outbound: TransportOption | None,
    inbound: TransportOption | None,
) -> dict[int, tuple[datetime, datetime]]:
    """按第一天到达酒店时间和最后一天离开酒店时间计算每天可游玩窗口。"""
    if not req.start_date or not req.end_date:
        return {}
    windows: dict[int, tuple[datetime, datetime]] = {}
    total_days = req.days
    end_default = default_day_end(req.pace.value)
    for index in range(total_days):
        current = req.start_date + timedelta(days=index)
        start_dt = datetime.combine(current, DEFAULT_DAY_START)
        end_dt = datetime.combine(current, end_default)
        if outbound and outbound.arrive_hotel:
            if current < outbound.arrive_hotel.date():
                start_dt = end_dt = datetime.combine(current, time(12, 0))
            elif current == outbound.arrive_hotel.date():
                start_dt = max(outbound.arrive_hotel, datetime.combine(current, time(8, 0)))
        if inbound and inbound.leave_hotel:
            if current > inbound.leave_hotel.date():
                start_dt = end_dt = datetime.combine(current, time(12, 0))
            elif current == inbound.leave_hotel.date():
                end_dt = min(end_dt, inbound.leave_hotel)
        if end_dt < start_dt:
            end_dt = start_dt
        rem = start_dt.minute % 5
        if rem:
            start_dt = start_dt.replace(second=0, microsecond=0) + timedelta(minutes=5 - rem)
        else:
            start_dt = start_dt.replace(second=0, microsecond=0)
        rem = end_dt.minute % 5
        if rem:
            end_dt = end_dt.replace(second=0, microsecond=0) - timedelta(minutes=rem)
        windows[index] = (start_dt, end_dt)
    return windows


def build_budget(
    req: TripRequirements,
    days: list[DayPlan],
    outbound: TransportOption | None,
    inbound: TransportOption | None,
    *,
    extra_incomplete: Iterable[str] = (),
) -> "BudgetBreakdown":
    from app.domain.models import BudgetBreakdown

    budget = BudgetBreakdown(
        mode=req.budget_mode,
        limit=req.budget_limit_group(),
        limit_scope=req.budget_scope,
        incomplete_reasons=list(extra_incomplete),
    )
    for label, option in (("去程", outbound), ("返程", inbound)):
        if option is None:
            budget.incomplete_reasons.append(f"{label}交通尚未确定，费用未计入")
            continue
        if option.direction == "outbound":
            if option.group_price is None:
                budget.incomplete_reasons.append(f"{label}交通缺少报价")
            else:
                budget.transport_outbound = round(float(option.group_price), 2)
                if not option.price_complete:
                    budget.incomplete_reasons.append(f"{label}报价缺少税费/附加费，总价不完整")
        else:
            if option.group_price is None:
                budget.incomplete_reasons.append(f"{label}交通缺少报价")
            else:
                budget.transport_return = round(float(option.group_price), 2)
                if not option.price_complete:
                    budget.incomplete_reasons.append(f"{label}报价缺少税费/附加费，总价不完整")

    from app.domain.costing import accommodation_estimate, add_estimate_details
    lodging = accommodation_estimate(req, outbound, inbound)
    from app.domain.hotel_quotes import quoted_lodging
    selected_lodging = quoted_lodging(req, days, outbound, inbound)
    if selected_lodging is not None:
        lodging = selected_lodging
    if lodging["amount"] is None:
        budget.incomplete_reasons.append("已订酒店价格未知，住宿费用未计入总价" if req.hotel.booked else "酒店实时报价未取得，住宿未计入总价，不能确认全程预算")
    else:
        budget.accommodation = round(lodging["amount"], 2)

    for day in days:
        for item in day.items:
            if item.type == ItemType.MEAL:
                budget.meals += item.cost
            elif item.type == ItemType.SIGHT:
                if "票价未核验" in (item.cost_note or "") and "门票估算预留" not in item.cost_note and not item.locked:
                    from app.domain.costing import ticket_reserve
                    reserve = ticket_reserve(req)
                    item.cost, item.cost_note = reserve["amount"], reserve["note"]
                budget.tickets += item.cost
                if "门票估算预留" in item.cost_note and not item.locked:
                    item.fact_type = FactType.MODEL_ESTIMATE
                if "票价未核验" in (item.cost_note or ""):
                    budget.incomplete_reasons.append(f"“{item.title}”票价待核验" + ("，已计入估算预留" if "门票估算预留" in item.cost_note else "，未计入总价"))
            elif item.type in {ItemType.TRANSFER, ItemType.TRANSPORT}:
                budget.local_transport += item.cost
                if "费用未计入" in (item.cost_note or "") or "费用未计入" in (item.notes or ""):
                    budget.incomplete_reasons.append(f"“{item.title}”交通费用未查询，未计入总价")

    transit_days = [day for day in days if day.window_start >= day.window_end and any(item.type == ItemType.TRANSPORT for item in day.items)]
    if transit_days:
        from app.domain.costing import spending_standard
        transit_meals = len(transit_days) * 2 * spending_standard(req)['meal'] * req.group_size
        budget.meals += transit_meals
        budget.estimated_categories.append('在途餐饮')
        budget.assumptions.append(f'{len(transit_days)}个纯交通日，按每人每天2餐计入在途餐饮预留 ¥{transit_meals:g}，非列车菜单报价')
    budget.meals = round(budget.meals, 2)
    budget.tickets = round(budget.tickets, 2)
    budget.local_transport = round(budget.local_transport, 2)
    # 去重但保持顺序
    budget.incomplete_reasons = list(dict.fromkeys(budget.incomplete_reasons))
    budget.recompute(max(1, req.group_size))
    return add_estimate_details(budget, req, days, lodging)


def validate_itinerary(
    req: TripRequirements,
    days: list[DayPlan],
    budget: "BudgetBreakdown",
    evidence: list[Evidence],
    *,
    windows: dict[int, tuple[datetime, datetime]] | None = None,
    base_days: list[DayPlan] | None = None,
    scope_day_indexes: list[int] | None = None,
    strict_scope: bool = False,
    max_sights_per_day: int | None = None,
    enforce_content_quality: bool = True,
    travel_times: dict[str, dict] | None = None,
) -> list[ValidationIssue]:
    from app.domain.models import BudgetBreakdown

    issues: list[ValidationIssue] = []
    evidence_by_id = {ev.id: ev for ev in evidence}
    from app.domain.hotel_quotes import validate_quotes
    issues.extend(validate_quotes(req, days, evidence))
    used_sources = {identity for day in days for item in day.items for identity in item.evidence_ids}
    return_dates = [datetime.fromisoformat(ev.payload['option']['leave_hotel']).date() for ev in evidence
                    if ev.id in used_sources and ev.kind == 'transport' and ev.payload.get('option', {}).get('direction') == 'return'
                    and ev.payload['option'].get('leave_hotel')]
    return_day = min(return_dates) if return_dates else None
    for landmark in req.destination_landmarks:
        if not any(landmark in item.title for day in days for item in day.items if item.type==ItemType.SIGHT):
            issues.append(_issue("required_landmark_missing",Severity.ERROR,f"行程未安排用户指定的{landmark}",fixable=True))
    windows = windows or {}

    if req.start_date and req.end_date:
        expected = req.days
        if len(days) != expected:
            issues.append(
                _issue(
                    "day_count_mismatch",
                    Severity.ERROR,
                    f"行程包含 {len(days)} 天，但需求日期跨越 {expected} 天",
                    fixable=True,
                )
            )
        expected_dates = [req.start_date + timedelta(days=i) for i in range(expected)]
        actual_dates = [d.date for d in days]
        if actual_dates != expected_dates[: len(actual_dates)]:
            issues.append(
                _issue(
                    "date_inconsistent",
                    Severity.ERROR,
                    "行程日期与需求日期不连续或不一致",
                    fixable=True,
                    category="sequence",
                    owner="planner",
                    requires_user_decision=False,
                )
            )
    indexes = [d.day_index for d in days]
    if indexes != list(range(len(days))):
        issues.append(
            _issue(
                "day_index_invalid",
                Severity.ERROR,
                "行程的天序号必须从 0 连续递增",
                fixable=True,
            )
        )

    for day in days:
        if day.window_end <= day.window_start:
            issues.append(
                _issue(
                    "playable_window_empty",
                    Severity.WARNING,
                    f"{day.date} 没有可游玩时间窗口，只能安排交通",
                    day_index=day.day_index,
                )
            )
        # 时间重叠
        ordered = sorted(day.items, key=lambda item: item.start)
        for prev, nxt in zip(ordered, ordered[1:]):
            if nxt.start < prev.end:
                issues.append(
                    _issue(
                        "item_overlap",
                        Severity.ERROR,
                        f"{day.date} 的“{prev.title}”与“{nxt.title}”时间重叠",
                        day_index=day.day_index,
                        item_id=nxt.id,
                        fixable=True,
                    )
                )
        for item in day.items:
            # 最后一天取行李、吃饭及返回酒店也必须在离店前完成。
            # 景点已有下方完整核验；其他活动不能绕过返程时间边界。
            boundary = windows.get(day.day_index)
            if (boundary and (day.day_index == req.days - 1 or boundary[0] == boundary[1] or (return_day and day.date >= return_day)) and
                (item.type in {ItemType.MEAL,ItemType.REST} or
                 (item.type == ItemType.TRANSFER and "市内交通全组费用" in item.cost_note)) and
                item.end > boundary[1] + timedelta(minutes=1)):
                issues.append(_issue("outside_playable_window",Severity.ERROR,
                    f"“{item.title}”结束于{item.end:%H:%M}，晚于返程离店时间{boundary[1]:%H:%M}",
                    day_index=day.day_index,item_id=item.id,fixable=True))
            if item.type != ItemType.TRANSPORT and item.start.date() != day.date:
                issues.append(
                    _issue(
                        "item_date_mismatch",
                        Severity.ERROR,
                        f"“{item.title}”的时间不在 {day.date} 当天",
                        day_index=day.day_index,
                        item_id=item.id,
                        fixable=True,
                    )
                )
            if item.type in WINDOW_CHECK_TYPES:
                window = windows.get(day.day_index)
                if window:
                    start_bound, end_bound = window
                    if item.start < start_bound - timedelta(minutes=1):
                        issues.append(
                            _issue(
                                "outside_playable_window",
                                Severity.ERROR,
                                f"“{item.title}”开始于 {item.start:%H:%M}，早于当天可游玩起点 {start_bound:%H:%M}",
                                day_index=day.day_index,
                                item_id=item.id,
                                fixable=True,
                            )
                        )
                    if item.end > end_bound + timedelta(minutes=1):
                        issues.append(
                            _issue(
                                "outside_playable_window",
                                Severity.ERROR,
                                f"“{item.title}”结束于 {item.end:%H:%M}，晚于当天可游玩终点 {end_bound:%H:%M}",
                                day_index=day.day_index,
                                item_id=item.id,
                                fixable=True,
                            )
                        )
                poi_ev = _poi_evidence_for(item, evidence_by_id)
                if poi_ev is None:
                    issues.append(
                        _issue(
                            "sight_without_evidence",
                            Severity.ERROR,
                            f"“{item.title}”没有对应的景点资料来源，不能作为已核验安排",
                            day_index=day.day_index,
                            item_id=item.id,
                            fixable=True,
                        )
                    )
                else:
                    issues.extend(_check_poi_rules(day, item, poi_ev))
            if item.type == ItemType.MEAL:
                if item.start.time() < MEAL_EARLIEST or item.end.time() > MEAL_LATEST:
                    issues.append(
                        _issue(
                            "meal_outside_hours",
                            Severity.WARNING,
                            f"“{item.title}”的用餐时间不在 07:00–22:00 的常规范围",
                            day_index=day.day_index,
                            item_id=item.id,
                        )
                    )
            # 证据引用完整性
            for evidence_id in item.evidence_ids:
                if evidence_id not in evidence_by_id:
                    issues.append(
                        _issue(
                            "evidence_reference_missing",
                            Severity.ERROR,
                            f"“{item.title}”引用了不存在的证据 {evidence_id}",
                            day_index=day.day_index,
                            item_id=item.id,
                        )
                    )

    if budget.limit is not None and budget.total > budget.limit + 0.01:
        # 交通占比高时先交给交通模块换候选，而不是一律让规划器重写日程。
        transport_share = ((budget.transport_outbound + budget.transport_return) / budget.total
                           if budget.total else 0.0)
        issues.append(
            _issue(
                "budget_exceeded",
                Severity.ERROR,
                f"总费用 ¥{budget.total:.0f} 超过预算上限 ¥{budget.limit:.0f}（超出 ¥{budget.total - budget.limit:.0f}）",
                fixable=True,
                owner="transport" if transport_share >= 0.6 else "planner",
                category="budget",
                suggestion="减少门票/餐饮支出，或放宽预算；系统不会自动修改预算。",
            )
        )
    if not budget.complete:
        reasons = "；".join(budget.incomplete_reasons)
        owner = ("transport" if ("交通" in reasons and "住宿" not in reasons)
                 else "research" if "住宿" in reasons or "酒店" in reasons else "planner")
        issues.append(
            _issue(
                "budget_incomplete",
                Severity.WARNING,
                "总预算不完整：" + reasons,
                category="price",
                owner=owner,
                evidence_state="missing",
            )
        )

    # 交通证据的时间与价格状态：门到门缺口、跨城末段、票价不完整必须显式呈现，
    # 不能因为草案已经生成就当作全部核实。缺证据用 missing，与“已证实违规”区分。
    checked_options: set[str] = set()
    for ev in evidence:
        if ev.kind != "transport" or ev.id not in used_sources:
            continue
        option = ev.payload.get("option") or {}
        identity = str(option.get("id") or "")
        if not option or identity in checked_options:
            continue
        checked_options.add(identity)
        direction = "去程" if option.get("direction") == "outbound" else "返程"
        for pending in option.get("verification_pending") or []:
            code = pending.get("code")
            if code == 'connection_route_unverified':
                issues.append(_issue('connection_route_unverified',Severity.ERROR,
                    f'{direction}中转缺少实际站间路线依据，不能确认衔接可行',evidence_ids=[ev.id],
                    fixable=True,category='time',owner='transport',evidence_state='missing',
                    suggestion='补查站间路线、进出站缓冲与接驳费用'))
            elif code == "intercity_home_transfer_unverified":
                issues.append(_issue(
                    "intercity_transfer_unverified", Severity.ERROR,
                    f"{direction}抵达 {pending.get('station') or pending.get('city') or '外地站点'}"
                    "后缺少返回出发城市的路线依据，尚未完成返程路线",
                    evidence_ids=[ev.id], fixable=True, category="time", owner="transport",
                    evidence_state="missing", suggestion="补查末段城际接驳，或让用户选择其他返程"))
            elif code in {"home_transfer_unverified", "origin_transfer_unverified",
                          "hotel_transfer_unverified", "hotel_departure_transfer_unverified"}:
                issues.append(_issue(
                    "transport_transfer_estimated", Severity.WARNING,
                    f"{direction}有一端接驳没有路线依据，门到门时间含估算",
                    evidence_ids=[ev.id], category="time", owner="transport", evidence_state="missing"))
            elif code in {"home_transfer_estimated", "home_transfer_reference_point"}:
                issues.append(_issue(
                    "home_arrival_estimated", Severity.INFO,
                    (f"{direction}到家时间按出发城市参考点或标准耗时估算，不构成精确上门承诺"),
                    evidence_ids=[ev.id], category="time", owner="transport", evidence_state="missing"))
        price_status = option.get("price_status")
        if price_status == "fare_only":
            issues.append(_issue(
                "transport_price_incomplete", Severity.WARNING,
                f"{direction}交通只有票面价，税费/附加费未确认，费用为下限估算",
                evidence_ids=[ev.id], category="price", owner="transport", evidence_state="missing"))
        elif price_status == "unknown":
            issues.append(_issue(
                "transport_price_unknown", Severity.WARNING,
                f"{direction}交通没有可用成人票面价，费用未计入总价",
                evidence_ids=[ev.id], category="price", owner="transport", evidence_state="missing"))
        elif option.get("availability_status") == "unknown":
            issues.append(_issue(
                "transport_availability_unknown", Severity.WARNING,
                f"{direction}交通余票/可售状态未核实，不代表可按此价购买",
                evidence_ids=[ev.id], category="price", owner="transport", evidence_state="missing"))

    # 天气与户外安排冲突（仅提示，不阻断）
    weather_evs = [
        ev for ev in evidence if ev.kind == "weather" and ev.status.value == "ok" and ev.payload.get("condition")
    ]
    rain_dates = {
        ev.payload.get("date")
        for ev in weather_evs
        if any(token in str(ev.payload.get("condition", "")) for token in ("雨", "雪"))
    }
    for day in days:
        if day.date.isoformat() not in rain_dates:
            continue
        for item in day.items:
            if item.type == ItemType.SIGHT:
                poi = _poi_evidence_for(item, evidence_by_id)
                indoor = bool(poi.payload.get("indoor")) if poi else False
                if not indoor:
                    issues.append(
                        _issue(
                            "weather_outdoor_conflict",
                            Severity.WARNING,
                            f"{day.date} 有降水，但“{item.title}”是户外安排",
                            day_index=day.day_index,
                            item_id=item.id,
                            suggestion="可改为室内景点，或准备雨具。",
                        )
                    )

    if strict_scope and base_days and scope_day_indexes is not None:
        issues.extend(check_revision_scope(base_days, days, scope_day_indexes))

    # 节奏容量：必须由代码检查，不能只依赖提示词。局部修改时只检查本次范围内日期，
    # 否则被冻结的旧日期一旦超限，会变成"规划器不许改、核验又不放过"的死锁。
    from app.domain.policies import (
        check_meal_variety,
        check_pace_capacity,
        check_sight_uniqueness,
        check_transfer_durations,
        effective_sights_limit,
    )

    capacity_limit = effective_sights_limit(req.pace.value, max_sights_per_day)
    target_indexes = {
        day.day_index for day in days
        if not (strict_scope and scope_day_indexes) or day.day_index in set(scope_day_indexes or [])
    }
    target_days = [day for day in days if day.day_index in target_indexes]
    issues.extend(
        check_pace_capacity(
            target_days,
            limit=capacity_limit,
            source="memory" if max_sights_per_day else "pace",
        )
    )
    # 餐饮与景点重复检查：模型在真实运行里出现过"同一天两餐同一家"、
    # "天安门/王府井各排两次"。重复占用时段属于可返工的结构问题，必须由代码兜底。
    # 手动编辑不走这两条：用户明确挑选并放置某个景点时，重复可能是有意为之，
    # 那里仍保留时间重叠、窗口、锁定等硬检查。
    if enforce_content_quality:
        issues.extend(check_meal_variety(days, target_indexes=target_indexes))
        issues.extend(check_sight_uniqueness(days, target_indexes=target_indexes))
        # 接驳时长与路线估算核对：只对模型生成的草案启用；手动编辑的接驳由
        # refresh_local_transfers 按同一份 routes 重算，天然一致。
        issues.extend(check_transfer_durations(days, travel_times, target_indexes=target_indexes))

    return issues


def _poi_evidence_for(item: ItineraryItem, evidence_by_id: dict[str, Evidence]) -> Evidence | None:
    for evidence_id in item.evidence_ids:
        ev = evidence_by_id.get(evidence_id)
        if ev and ev.kind == "poi" and ev.usable:
            return ev
    return None


def _check_poi_rules(day: DayPlan, item: ItineraryItem, ev: Evidence) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    payload = ev.payload
    open_time = payload.get("open_time") or ""
    close_time = payload.get("close_time") or ""
    try:
        if open_time:
            open_dt = datetime.combine(day.date, time.fromisoformat(open_time))
            if item.start < open_dt:
                issues.append(
                    _issue(
                        "poi_not_open",
                        Severity.ERROR,
                        f"“{item.title}”在 {open_time} 才开放，当前安排开始于 {item.start:%H:%M}",
                        day_index=day.day_index,
                        item_id=item.id,
                        evidence_ids=[ev.id],
                        fixable=True,
                    )
                )
        if close_time:
            close_dt = datetime.combine(day.date, time.fromisoformat(close_time))
            if item.end > close_dt:
                issues.append(
                    _issue(
                        "poi_closed",
                        Severity.ERROR,
                        f"“{item.title}”在 {close_time} 关闭，当前安排结束于 {item.end:%H:%M}",
                        day_index=day.day_index,
                        item_id=item.id,
                        evidence_ids=[ev.id],
                        fixable=True,
                    )
                )
    except ValueError:
        pass
    closed_weekdays = payload.get("closed_weekdays") or []
    if day.date.weekday() in closed_weekdays:
        issues.append(
            _issue(
                "poi_closed_weekday",
                Severity.ERROR,
                f"{day.date} 是闭馆日，“{item.title}”无法参观",
                day_index=day.day_index,
                item_id=item.id,
                evidence_ids=[ev.id],
                fixable=True,
            )
        )
    if payload.get("reservation") == "unknown":
        issues.append(
            _issue(
                "reservation_unverified",
                Severity.WARNING,
                f"“{item.title}”的预约/开放规则尚未核验，请在出发前查询发布方信息",
                day_index=day.day_index,
                item_id=item.id,
                evidence_ids=[ev.id],
            )
        )
    return issues


def check_revision_scope(
    base_days: list[DayPlan],
    new_days: list[DayPlan],
    scope_day_indexes: list[int],
) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    base_by_index = {d.day_index: d for d in base_days}
    new_by_index = {d.day_index: d for d in new_days}
    scope = set(scope_day_indexes)
    for index, base_day in base_by_index.items():
        if index in scope:
            continue
        new_day = new_by_index.get(index)
        if new_day is None:
            issues.append(
                _issue(
                    "scope_day_missing",
                    Severity.ERROR,
                    f"未修改的第 {index + 1} 天从提案中丢失",
                    day_index=index,
                )
            )
        elif canonicalize_day(base_day) != canonicalize_day(new_day):
            issues.append(
                _issue(
                    "scope_violation",
                    Severity.ERROR,
                    f"用户只允许修改第 {sorted(i + 1 for i in scope)} 天，但第 {index + 1} 天也发生了变化",
                    day_index=index,
                )
            )
    # 锁定酒店：基准行程中的酒店条目必须原样保留
    locked_hotel_titles = {
        item.title
        for day in base_days
        for item in day.items
        if item.type == ItemType.HOTEL and item.locked
    }
    new_locked = {
        item.title
        for day in new_days
        for item in day.items
        if item.type == ItemType.HOTEL and item.locked
    }
    missing = locked_hotel_titles - new_locked
    if missing:
        issues.append(
            _issue(
                "locked_hotel_changed",
                Severity.ERROR,
                f"已订酒店不能更换，但提案中缺少：{'、'.join(sorted(missing))}",
            )
        )
    # 锁定的已购交通条目必须保留
    base_locked = {
        item.title
        for day in base_days
        for item in day.items
        if item.locked and item.type == ItemType.TRANSPORT
    }
    new_locked_transport = {
        item.title
        for day in new_days
        for item in day.items
        if item.locked and item.type == ItemType.TRANSPORT
    }
    missing_transport = base_locked - new_locked_transport
    if missing_transport:
        issues.append(
            _issue(
                "locked_transport_changed",
                Severity.ERROR,
                f"已购交通不能更改，但提案中缺少：{'、'.join(sorted(missing_transport))}",
            )
        )
    return issues


def canonicalize_day(day: DayPlan) -> dict[str, Any]:
    """用于“未修改日期必须完全一致”的比较，忽略条目 id。"""
    return {
        "date": day.date.isoformat(),
        "day_index": day.day_index,
        "title": day.title,
        "window_start": day.window_start.isoformat(),
        "window_end": day.window_end.isoformat(),
        "items": [
            {
                "type": item.type.value,
                "title": item.title,
                "start": item.start.isoformat(),
                "end": item.end.isoformat(),
                "location": item.location.model_dump(mode="json") if item.location else None,
                "cost": round(item.cost, 2),
                "evidence_ids": sorted(item.evidence_ids),
                "fact_type": item.fact_type.value,
                "locked": item.locked,
                "notes": item.notes,
            }
            for item in day.items
        ],
    }


FIELD_LABELS = {
    "start": "开始时间",
    "end": "结束时间",
    "cost": "费用",
    "notes": "说明",
    "evidence_ids": "信息来源",
    "location": "地点",
}


def _item_signature(item: ItineraryItem) -> tuple[str, str]:
    return (item.type.value, item.title)


def _item_snapshot(item: ItineraryItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "type": item.type.value,
        "title": item.title,
        "start": item.start.isoformat(),
        "end": item.end.isoformat(),
        "cost": round(item.cost, 2),
        "fact_type": item.fact_type.value,
        "evidence_ids": list(item.evidence_ids),
        "notes": item.notes,
    }


def _diff_items(before: list[ItineraryItem], after: list[ItineraryItem]) -> list[ChangedItem]:
    before_map: dict[tuple[str, str], list[ItineraryItem]] = defaultdict(list)
    after_map: dict[tuple[str, str], list[ItineraryItem]] = defaultdict(list)
    for item in before:
        before_map[_item_signature(item)].append(item)
    for item in after:
        after_map[_item_signature(item)].append(item)

    changes: list[ChangedItem] = []
    for signature in sorted(set(before_map) | set(after_map)):
        old_list = before_map.get(signature, [])
        new_list = after_map.get(signature, [])
        paired = min(len(old_list), len(new_list))
        for old, new in zip(old_list[:paired], new_list[:paired]):
            field_changes: list[FieldChange] = []
            for field in ("start", "end", "cost", "notes"):
                old_value = getattr(old, field)
                new_value = getattr(new, field)
                if isinstance(old_value, datetime):
                    old_value = old_value.isoformat()
                if isinstance(new_value, datetime):
                    new_value = new_value.isoformat()
                if field == "cost":
                    old_value, new_value = round(old.cost, 2), round(new.cost, 2)
                if old_value != new_value:
                    field_changes.append(
                        FieldChange(
                            field=field,
                            label=FIELD_LABELS.get(field, field),
                            before=old_value,
                            after=new_value,
                        )
                    )
            if sorted(old.evidence_ids) != sorted(new.evidence_ids):
                field_changes.append(
                    FieldChange(
                        field="evidence_ids",
                        label=FIELD_LABELS["evidence_ids"],
                        before=old.evidence_ids,
                        after=new.evidence_ids,
                    )
                )
            if field_changes:
                changes.append(
                    ChangedItem(
                        kind="modified",
                        item_type=new.type.value,
                        title=new.title,
                        before=_item_snapshot(old),
                        after=_item_snapshot(new),
                        field_changes=field_changes,
                        time_delta_minutes=new.minutes - old.minutes,
                        cost_delta=round(new.cost - old.cost, 2),
                        evidence_ids=sorted(set(old.evidence_ids) | set(new.evidence_ids)),
                    )
                )
        for old in old_list[paired:]:
            changes.append(
                ChangedItem(
                    kind="removed",
                    item_type=old.type.value,
                    title=old.title,
                    before=_item_snapshot(old),
                    cost_delta=round(-old.cost, 2),
                    time_delta_minutes=-old.minutes,
                    evidence_ids=old.evidence_ids,
                )
            )
        for new in new_list[paired:]:
            changes.append(
                ChangedItem(
                    kind="added",
                    item_type=new.type.value,
                    title=new.title,
                    after=_item_snapshot(new),
                    cost_delta=round(new.cost, 2),
                    time_delta_minutes=new.minutes,
                    evidence_ids=new.evidence_ids,
                )
            )
    return changes


def diff_days(
    base_days: list[DayPlan],
    new_days: list[DayPlan],
    scope_day_indexes: list[int] | None = None,
) -> ChangeSummary:
    base_by_index = {d.day_index: d for d in base_days}
    new_by_index = {d.day_index: d for d in new_days}
    scope = set(scope_day_indexes) if scope_day_indexes is not None else set(base_by_index)
    summary = ChangeSummary(scope_day_indexes=sorted(scope))
    for index in sorted(scope):
        base_day = base_by_index.get(index)
        new_day = new_by_index.get(index)
        if base_day is None or new_day is None:
            continue
        items = _diff_items(base_day.items, new_day.items)
        cost_before = round(sum(i.cost for i in base_day.items), 2)
        cost_after = round(sum(i.cost for i in new_day.items), 2)
        day_diff = DayDiff(
            date=new_day.date,
            day_index=index,
            changed=bool(items) or canonicalize_day(base_day) != canonicalize_day(new_day),
            items=items,
            cost_before=cost_before,
            cost_after=cost_after,
            cost_delta=round(cost_after - cost_before, 2),
            time_before_minutes=sum(i.minutes for i in base_day.items),
            time_after_minutes=sum(i.minutes for i in new_day.items),
        )
        summary.days.append(day_diff)
        summary.cost_before += cost_before
        summary.cost_after += cost_after
        summary.added_count += sum(1 for c in items if c.kind == "added")
        summary.removed_count += sum(1 for c in items if c.kind == "removed")
        summary.modified_count += sum(1 for c in items if c.kind == "modified")
        summary.time_delta_minutes += day_diff.time_after_minutes - day_diff.time_before_minutes
    summary.unchanged_day_indexes = sorted(set(base_by_index) - scope)
    summary.cost_before = round(summary.cost_before, 2)
    summary.cost_after = round(summary.cost_after, 2)
    summary.cost_delta = round(summary.cost_after - summary.cost_before, 2)
    return summary


def has_errors(issues: Iterable[ValidationIssue]) -> bool:
    return any(issue.severity == Severity.ERROR for issue in issues)


def unresolved_errors(issues: Iterable[ValidationIssue]) -> list[ValidationIssue]:
    return [issue for issue in issues if issue.severity == Severity.ERROR]
