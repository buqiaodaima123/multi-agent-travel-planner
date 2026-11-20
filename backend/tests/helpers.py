from __future__ import annotations

from datetime import date, datetime, time, timedelta

from app.domain.models import (
    DayPlan,
    Evidence,
    EvidenceStatus,
    FactType,
    GeoPoint,
    ItemType,
    ItineraryItem,
    PoiInfo,
    TripRequirements,
)


def _anchored_start(days_ahead: int = 20) -> date:
    """基准行程日：相对"今天"取一个至少 days_ahead 天之后的周五。

    写死具体日期会让涉及报价有效期的用例过几天整批失败——飞猪会正确拒绝已过去的
    入住日期。这里固定取周五，是为了保持与原基准 2026-11-06（周五）相同的星期，
    避免景点闭馆日、班次表等与星期相关的规则改变预期。
    """
    start = date.today() + timedelta(days=days_ahead)
    return start + timedelta(days=(4 - start.weekday()) % 7)


BASE_START = _anchored_start()
BASE_END = BASE_START + timedelta(days=2)


def d(offset: int) -> str:
    """相对基准行程日的日期字符串：d(0) 是第一天，d(4) 是第五天，d(-5) 是基准日之前。"""
    return (BASE_START + timedelta(days=offset)).isoformat()


def at(offset: int, hour: int = 0, minute: int = 0) -> datetime:
    """相对基准行程日的时刻：at(0, 7, 30) 即第一天 07:30。"""
    return datetime.combine(BASE_START + timedelta(days=offset), time(hour, minute))


START_DATE = d(0)
END_DATE = d(2)
EARLIEST = f"{START_DATE}T06:30"
LATEST = f"{END_DATE}T22:00"


FULL_REQ = {
    "origin_city": "哈尔滨",
    "destination_city": "杭州",
    "start_date": START_DATE,
    "end_date": END_DATE,
    "duration_days": 3,
    "earliest_departure": EARLIEST,
    "latest_return": LATEST,
    "travelers": {"adults": 2},
    "budget": 6500,
    "budget_scope": "total",
    "interests": ["自然景观"],
    "pace": "relaxed",
    "hotel": {
        "booked": True,
        "name": "杭州西湖国宾馆",
        "address": "西湖边",
        "location": {"name": "杭州西湖国宾馆", "lat": 30.247, "lon": 120.148},
        "total_price": 1800,
    },
}


def create_trip(service, requirements=None, message=""):
    payload = dict(FULL_REQ) if requirements is None else requirements
    return service.create_trip(message=message, requirements=payload)


def confirm_requirements(service, trip_id):
    return service.respond(trip_id, "confirm", {})


def accept_plan(service, trip_id):
    return service.respond(trip_id, "accept", {})


def planned_trip(service, requirements=None):
    created = create_trip(service, requirements)
    trip_id = created["trip"]["id"]
    confirmed = confirm_requirements(service, trip_id)
    assert confirmed["pending_action"]["type"] == "plan_confirmation"
    accepted = accept_plan(service, trip_id)
    assert accepted["trip"]["stage"] == "accepted"
    return accepted


def make_poi_evidence(name="西湖", ticket=0.0) -> Evidence:
    return Evidence(
        kind="poi",
        title=name,
        summary=f"{name} 测试证据",
        status=EvidenceStatus.OK,
        fact_type=FactType.FIXTURE,
        source_name="test",
        payload={
            "name": name,
            "ticket_price": ticket,
            "open_time": "09:00",
            "close_time": "18:00",
            "closed_weekdays": [],
            "reservation": "not_required",
            "indoor": False,
        },
    )


def simple_day(
    day_index: int,
    day_date: date,
    window_start: datetime,
    window_end: datetime,
    items: list[ItineraryItem],
) -> DayPlan:
    return DayPlan(
        date=day_date,
        day_index=day_index,
        title=f"第 {day_index + 1} 天",
        items=items,
        window_start=window_start,
        window_end=window_end,
    )


def sight(
    title: str,
    start: datetime,
    end: datetime,
    evidence_id: str,
    cost: float = 0.0,
) -> ItineraryItem:
    return ItineraryItem(
        type=ItemType.SIGHT,
        title=title,
        start=start,
        end=end,
        cost=cost,
        evidence_ids=[evidence_id],
        fact_type=FactType.FIXTURE,
        location=GeoPoint(name=title, lat=30.24, lon=120.15),
    )