"""行程内容质量：餐饮/景点不重复，接驳时长与路线估算相符。

背景：真实运行出现过 5 天行程里同一家餐厅吃了 3 次、天安门广场与王府井各排两次、
国博到景山 10 分钟的路写成 47 分钟。这些不是"模型发挥"，
是会被用户直接看见的低质量结果，必须由确定性规则兜底。
"""

from __future__ import annotations

from datetime import date, datetime

from app.domain.models import BudgetBreakdown, GeoPoint, ItemType, ItineraryItem, Severity, TripRequirements
from app.domain.policies import check_meal_variety, check_sight_uniqueness, check_transfer_durations
from app.domain.rules import validate_itinerary
from tests.helpers import simple_day


def _item(kind: ItemType, title: str, place: str, start_hour: int, end_hour: int) -> ItineraryItem:
    day = date(2026, 11, 7)
    return ItineraryItem(
        type=kind, title=title,
        start=datetime.combine(day, datetime.min.time()).replace(hour=start_hour),
        end=datetime.combine(day, datetime.min.time()).replace(hour=end_hour),
        location=GeoPoint(name=place),
        evidence_ids=["ev_test"],
    )


def _span(kind: ItemType, title: str, place: str, start: tuple[int, int], end: tuple[int, int]) -> ItineraryItem:
    """按分钟精度构造条目，用于接驳时长这类需要精确到分钟的用例。"""
    day = date(2026, 11, 7)
    base = datetime.combine(day, datetime.min.time())
    return ItineraryItem(
        type=kind, title=title,
        start=base.replace(hour=start[0], minute=start[1]),
        end=base.replace(hour=end[0], minute=end[1]),
        location=GeoPoint(name=place),
        evidence_ids=["ev_test"],
    )


def _day(index: int, date_text: date, items: list[ItineraryItem]):
    return simple_day(
        index, date_text,
        datetime.combine(date_text, datetime.min.time()).replace(hour=9),
        datetime.combine(date_text, datetime.min.time()).replace(hour=21),
        items,
    )


def _codes(issues) -> list[str]:
    return [issue.code for issue in issues]


def _route(minutes: int, mode: str = "transit", distance: float | None = None) -> dict[str, dict]:
    route: dict[str, object] = {"minutes": minutes, "mode": mode, "cost": 3.0}
    if distance is not None:
        route["distance_km"] = distance
    return {"天安门广场|景山公园": route}


def test_same_day_meal_repetition_is_error():
    """同一天午餐与晚餐同一家：必须返工，而不是当成"就近选择"。"""
    day = _day(0, date(2026, 11, 7), [
        _item(ItemType.MEAL, "午餐：护国寺小吃(肉市街店)", "护国寺小吃(肉市街店)", 12, 13),
        _item(ItemType.MEAL, "晚餐：护国寺小吃(肉市街店)", "护国寺小吃(肉市街店)", 19, 20),
    ])
    issues = check_meal_variety([day])
    assert _codes(issues) == ["meal_repeated_same_day"]
    assert issues[0].severity == Severity.ERROR and issues[0].fixable


def test_cross_day_meal_repetition_is_warning_only():
    """跨天重复只提醒：离线演示的轮换策略也会跨天复用，不能阻断计划。"""
    days = [
        _day(0, date(2026, 11, 7), [_item(ItemType.MEAL, "午餐：南门铜锅涮肉", "南门铜锅涮肉", 12, 13)]),
        _day(1, date(2026, 11, 8), [_item(ItemType.MEAL, "晚餐：南门铜锅涮肉", "南门铜锅涮肉", 19, 20)]),
    ]
    issues = check_meal_variety(days)
    assert _codes(issues) == ["meal_repeated_trip"]
    assert issues[0].severity == Severity.WARNING
    assert "2 次" in issues[0].message


def test_no_issue_when_every_meal_is_distinct():
    day = _day(0, date(2026, 11, 7), [
        _item(ItemType.MEAL, "午餐：金豆餐厅", "金豆餐厅", 12, 13),
        _item(ItemType.MEAL, "晚餐：南门铜锅涮肉", "南门铜锅涮肉", 19, 20),
    ])
    assert check_meal_variety([day]) == []


def test_repeated_sight_across_days_is_error():
    """同一个景点在两个日期各排一次：重复占用游玩时段，必须修正。"""
    days = [
        _day(0, date(2026, 11, 7), [_item(ItemType.SIGHT, "游览 天安门广场", "天安门广场", 10, 12)]),
        _day(3, date(2026, 11, 10), [_item(ItemType.SIGHT, "天安门广场", "天安门广场", 10, 11)]),
    ]
    issues = check_sight_uniqueness(days)
    assert _codes(issues) == ["sight_repeated"]
    assert issues[0].severity == Severity.ERROR
    assert "第 1、4 天" in issues[0].message


def test_revision_ignores_duplicates_between_frozen_days():
    """局部修改：两个冻结旧日期之间的历史重复不算新问题，不能阻断本次提案。"""
    days = [
        _day(0, date(2026, 11, 7), [_item(ItemType.SIGHT, "游览 天安门广场", "天安门广场", 10, 12)]),
        _day(1, date(2026, 11, 8), [_item(ItemType.SIGHT, "游览 天安门广场", "天安门广场", 10, 12)]),
        _day(2, date(2026, 11, 9), [_item(ItemType.SIGHT, "游览 北海公园", "北海公园", 10, 12)]),
    ]
    assert check_sight_uniqueness(days, target_indexes={2}) == []
    # 新日期如果又排了天安门，则必须报错（新增重复）。
    days[2] = _day(2, date(2026, 11, 9), [_item(ItemType.SIGHT, "游览 天安门广场", "天安门广场", 10, 12)])
    assert _codes(check_sight_uniqueness(days, target_indexes={2})) == ["sight_repeated"]


def test_place_comparison_ignores_verb_prefix():
    """「游览 X」与「前往 X」按地点名比较，不能因为标题不同就漏掉重复。"""
    day = _day(0, date(2026, 11, 7), [
        _item(ItemType.SIGHT, "游览 天安门广场", "天安门广场", 10, 12),
        _item(ItemType.SIGHT, "前往 天安门广场", "天安门广场", 14, 15),
    ])
    assert _codes(check_sight_uniqueness([day])) == ["sight_repeated"]


# ---------------------------------------------------------------- 接驳时长


def _transfer_day(planned_minutes: int, *, title: str = "公交/地铁前往景山公园") -> list:
    """天安门广场 → 景山公园，接驳占用 planned_minutes 分钟。"""
    start = 12 * 60
    end = start + planned_minutes
    return [_day(0, date(2026, 11, 7), [
        _item(ItemType.SIGHT, "游览 天安门广场", "天安门广场", 10, 12),
        _span(ItemType.TRANSFER, title, "景山公园", (12, 0), (end // 60, end % 60)),
        _span(ItemType.SIGHT, "游览 景山公园", "景山公园", (end // 60, end % 60), (14, 0)),
    ])]


def test_transfer_padding_beyond_route_estimate_is_error():
    """10 分钟的短途写成 47 分钟：凭空吃掉游玩时间，判错误并触发返工。"""
    issues = check_transfer_durations(_transfer_day(47), _route(10))
    assert _codes(issues) == ["transfer_duration_excessive"]
    assert issues[0].severity == Severity.ERROR and issues[0].fixable
    assert "47 分钟" in issues[0].message and "10 分钟" in issues[0].message


def test_moderate_transfer_overrun_is_warning_only():
    """32 分钟对 10 分钟：可能是等待/找路，只提醒，不阻断计划。"""
    issues = check_transfer_durations(_transfer_day(32), _route(10))
    assert _codes(issues) == ["transfer_duration_long"]
    assert issues[0].severity == Severity.WARNING


def test_transfer_too_short_for_route_is_warning():
    """40 分钟的路线只留 10 分钟：行程实际走不完，明确提醒。"""
    issues = check_transfer_durations(_transfer_day(10), _route(40))
    assert _codes(issues) == ["transfer_duration_short"]
    assert issues[0].severity == Severity.WARNING


def test_missing_route_is_not_guessed():
    """没有路线证据时不猜耗时：既不报错，也不假装已核验。"""
    assert check_transfer_durations(_transfer_day(47), {}) == []
    assert check_transfer_durations(_transfer_day(47), None) == []


def test_reverse_direction_route_is_matched():
    """路线矩阵是单向存储的；反向查询也要命中同一对地点。"""
    routes = {"景山公园|天安门广场": {"minutes": 10, "mode": "transit"}}
    assert _codes(check_transfer_durations(_transfer_day(47), routes)) == ["transfer_duration_excessive"]


def test_walking_transfer_gets_wider_tolerance():
    """标题写步行、路线按打车估算时放宽：走路更久是合理的，不能误判为加料。"""
    routes = {"天安门广场|景山公园": {"minutes": 10, "mode": "taxi"}}
    issues = check_transfer_durations(_transfer_day(40, title="步行前往景山公园"), routes)
    assert _codes(issues) == ["transfer_duration_long"]


def test_validate_itinerary_wires_route_check():
    """接线检查：旅行核验入口把路线矩阵传给接驳检查。"""
    req = TripRequirements(origin_city="北京", destination_city="北京", pace="intensive")
    days = _transfer_day(47)
    issues = validate_itinerary(
        req, days, BudgetBreakdown(), [], travel_times=_route(10),
        enforce_content_quality=True,
    )
    assert "transfer_duration_excessive" in _codes(issues)


def test_short_distance_long_transfer_is_flagged():
    """800 米写成 40 分钟：即使按打车估算只有 5 分钟，也明显不合理（步行约 12 分钟）。"""
    routes = {"天安门广场|景山公园": {"minutes": 5, "mode": "transit", "distance_km": 0.8}}
    issues = check_transfer_durations(_transfer_day(40), routes)
    assert _codes(issues) == ["transfer_duration_long"]
    assert "0.8 公里" in issues[0].message


def test_transit_label_matching_walking_time_is_flagged():
    """3.1 公里标「公交/地铁」却用了 47 分钟（步行速度）：时间不离谱，标注离谱。"""
    routes = {"天安门广场|景山公园": {"minutes": 16, "mode": "taxi", "distance_km": 3.1}}
    issues = check_transfer_durations(_transfer_day(47), routes)
    assert _codes(issues) == ["transfer_mode_mismatch"]
    assert issues[0].severity == Severity.WARNING
    assert "步行" in issues[0].suggestion
