"""D3 纯规则：日期、人群、开放区间、票种和预约窗口，不调用语言模型猜条件。"""

from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from app.places.contracts import OpeningHours
from app.places.query_contracts import (
    OpeningInterval, OpeningResult, ReservationResult, TicketOption, TicketResult,
)


def condition_match(conditions, visitor):
    """三态匹配；自然语言备注尚不可确定执行，保留 needs_context。"""
    unknown = bool(conditions.notes)
    if conditions.audience is not None:
        if visitor.audience is None:
            unknown = True
        elif conditions.audience != visitor.audience:
            return "not_applicable"
    for value, lower, upper in ((visitor.age, conditions.min_age, conditions.max_age),
                                 (visitor.height_cm, conditions.min_height_cm, conditions.max_height_cm)):
        if lower is None and upper is None:
            continue
        if value is None:
            unknown = True
        elif (lower is not None and value < lower) or (upper is not None and value > upper):
            return "not_applicable"
    return "needs_context" if unknown else "matched"


def _schedule(value: OpeningHours, day: date):
    """特殊日期完整替换当日星期规则，未列出的星期表示未知。"""
    return next((item for item in value.exceptions if item.date == day), None) or next(
        (item for item in value.weekly if day.isoweekday() in item.weekdays), None)


def opening_day(value: OpeningHours, day: date, valid_from: date):
    """先应用当日例外，再解析时段；明确闭馆日也禁止前一天夜场延伸进入。

    午夜区间以地点时区保存。上一个有效营业日的夜场可跨入今天，今天仅按未给出
    星期规则时不能据此断言全天安排完整，因此只在当日规则存在时合并这些区间。
    """
    schedule = _schedule(value, day)
    if schedule is None:
        return OpeningResult(timezone=value.timezone, reason="weekday_unspecified")
    if schedule.closed:
        return OpeningResult(status="closed", timezone=value.timezone)
    zone = ZoneInfo(value.timezone)
    def at(local_day, hour):
        """夏令时跳过或重复的墙上时间无法唯一映射时，要求补充依据而非擅选偏移。"""
        wall = datetime.combine(local_day, hour)
        candidate = wall.replace(tzinfo=zone)
        if candidate.astimezone(timezone.utc).astimezone(zone).replace(tzinfo=None) != wall:
            raise ValueError("nonexistent_local_time")
        if candidate.utcoffset() != candidate.replace(fold=1).utcoffset():
            raise ValueError("ambiguous_local_time")
        return candidate
    intervals = []
    try:
        for slot in schedule.slots:
            intervals.append(OpeningInterval(start=at(day, time.fromisoformat(slot.start)),
                end=at(day + timedelta(days=slot.end_day_offset), time.fromisoformat(slot.end))))
    except ValueError:
        return OpeningResult(timezone=value.timezone, reason="timezone_transition_requires_clarification")
    previous_day = day - timedelta(days=1)
    previous = _schedule(value, previous_day) if previous_day >= valid_from else None
    if previous and not previous.closed:
        for slot in previous.slots:
            if slot.end_day_offset:
                try:
                    intervals.append(OpeningInterval(start=at(day, time(0)), end=at(day, time.fromisoformat(slot.end))))
                except ValueError:
                    return OpeningResult(timezone=value.timezone, reason="timezone_transition_requires_clarification")
    # 合并相接/重叠区间，保留午间休息的缺口，核验必须完整包含在其中一个区间里。
    merged = []
    for interval in sorted(intervals, key=lambda item: item.start):
        if interval.end <= interval.start:
            continue
        if merged and interval.start <= merged[-1].end:
            merged[-1].end = max(merged[-1].end, interval.end)
        else:
            merged.append(interval)
    return OpeningResult(status="open", timezone=value.timezone, intervals=merged)


def merge_opening(entries, pending):
    """不同规则不擅自拼接；一致来源可并存，未知适用条件阻止积极开放结论。"""
    if pending:
        return OpeningResult(reason="opening_requires_context_or_recheck")
    if not entries:
        return OpeningResult(reason="opening_missing")
    groups = {}
    for fact_id, resolved in entries:
        key = resolved.model_dump_json(exclude={"fact_ids"})
        groups.setdefault(key, []).append(fact_id)
    if len(groups) != 1:
        return OpeningResult(status="ambiguous", reason="multiple_opening_rules")
    result = entries[0][1].model_copy(deep=True)
    result.fact_ids = [fact_id for fact_id, _ in entries]
    return result


def resolve_ticket(entries, pending):
    """按票种、完整票务内容去重，不自动选择最低价格或合并不同包含项目。"""
    groups = {}
    for fact_id, variant, ticket in entries:
        key = (variant, ticket.model_dump_json())
        if key not in groups:
            groups[key] = TicketOption(variant_key=variant, ticket_name=ticket.ticket_name,
                amount_minor=ticket.amount_minor, currency=ticket.currency, includes=ticket.includes,
                channel=ticket.channel, fact_ids=[])
        groups[key].fact_ids.append(fact_id)
    options = list(groups.values())
    if pending:
        return TicketResult(status="needs_context", options=options, reason="ticket_requires_context_or_recheck")
    if len(options) > 1:
        return TicketResult(status="ambiguous", options=options, reason="ticket_variant_required")
    if not options:
        return TicketResult(reason="ticket_missing")
    if options[0].amount_minor is None:
        return TicketResult(options=options, reason="ticket_amount_unknown")
    return TicketResult(status="known", selected=options[0], options=options)


def resolve_reservation(entries, pending, visit_date, today):
    """预约提前区间转为可办理日期；不把规则已核验说成预约已完成。"""
    if pending or not entries:
        return ReservationResult()
    signatures = {value.model_dump_json() for _, value in entries}
    if len(signatures) != 1:
        return ReservationResult(status="ambiguous")
    value = entries[0][1]
    start = visit_date - timedelta(days=value.max_advance_days) if value.max_advance_days is not None else None
    end = visit_date - timedelta(days=value.min_advance_days) if value.min_advance_days is not None else None
    window = "unknown"
    if start and today < start:
        window = "not_yet_open"
    elif end and today > end:
        window = "deadline_passed"
    elif start is not None and end is not None:
        window = "open"
    return ReservationResult(status="unknown" if value.required is None else ("required" if value.required else "not_required"),
        channel=value.channel, min_advance_days=value.min_advance_days, max_advance_days=value.max_advance_days,
        earliest_booking_date=start, latest_booking_date=end, booking_window_status=window,
        instructions=value.instructions, fact_ids=[fact_id for fact_id, _ in entries])
