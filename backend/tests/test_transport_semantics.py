"""交通候选分层、价格语义与门到门时间的针对性回归。

供应商响应全部为合成数据；断言不依赖真实服务或本次未发生的联调。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agents.transport import TransportAgent
from app.config import Settings
from app.domain.door_to_door import TransferPlan, outbound_timeline, return_timeline
from app.domain.models import (
    DayPlan,
    Evidence,
    FactType,
    ItineraryItem,
    ItemType,
    Severity,
    TransportOffer,
    Trip,
    TripRequirements,
)
from app.domain.rules import build_budget, validate_itinerary
from app.tools.base import RunContext
from app.tools.transport_service import TransportService, can_plan_option, planning_blocker

AT = datetime(2026, 11, 6, 8, 0)


def requirements(**overrides) -> TripRequirements:
    data = {
        "origin_city": "哈尔滨", "destination_city": "杭州",
        "start_date": "2026-11-06", "end_date": "2026-11-06", "duration_days": 1,
        "earliest_departure": "2026-11-06T04:00", "latest_return": "2026-11-06T23:00",
        "travelers": {"adults": 2}, "budget_mode": "estimate", "max_transfers": 0,
    }
    data.update(overrides)
    return TripRequirements.model_validate(data)


def runtime(repo, req, *, offline=False, settings=None):
    trip = repo.create_trip(Trip(requirements=req))
    repo.create_run("run_transport_semantics", trip.id, "real", "v2")
    settings = settings or Settings(_env_file=None, offline_demo=offline, max_transport_candidates=3,
                                    max_transport_pool=40)
    return RunContext(repo, trip.id, "run_transport_semantics", settings=settings)


def offer(direction, code, depart, arrive, price, *, mode="train", cabin="二等座", **extra):
    return TransportOffer(direction=direction, mode=mode, code=code, cabin=cabin,
                          from_city="哈尔滨" if direction == "outbound" else "杭州",
                          to_city="杭州" if direction == "outbound" else "哈尔滨",
                          from_station="哈尔滨站" if direction == "outbound" else "杭州东站",
                          to_station="杭州东站" if direction == "outbound" else "哈尔滨站",
                          depart=depart, arrive=arrive, price_per_person=price,
                          seats_available=extra.pop("seats_available", 10),
                          price_complete=extra.pop("price_complete", True), currency="CNY", **extra)


def test_train_fare_without_fee_breakdown_can_plan_but_is_not_claimed_complete(repo):
    """有票面价但 price_complete=false 的铁路报价进入估算规划，并标明附加费用未确认。"""
    req = requirements()
    rt = runtime(repo, req)
    service = TransportService(rt.settings, rt)
    quoted = offer("outbound", "G1", AT, AT + timedelta(hours=6), 320, price_complete=False,
                   quote_provider="tripmatch", quote_price_basis="adult", availability_status="available",
                   seats_available=None)
    option = service._build_option([quoted], req, "outbound")
    assert option.group_price == 640  # 2 名计费乘客
    assert option.price_status == "fare_only"
    assert not option.price_complete and not option.bookable
    assert can_plan_option(option, req)
    assert "税费" in option.availability_note


def test_unknown_fare_without_quote_is_a_price_problem_not_a_time_problem(repo):
    """没有票面价且没有外部报价时归为价格问题，不能被说成时间不可行或停留时间不足。"""
    req = requirements()
    rt = runtime(repo, req)
    service = TransportService(rt.settings, rt)
    unknown = offer("outbound", "G1", AT, AT + timedelta(hours=6), None)
    option = service._build_option([unknown], req, "outbound")
    assert option.time_feasible is True and option.price_status == "unknown"
    assert planning_blocker(option, req) == "price_unavailable"


def test_budget_shortfall_keeps_time_feasible_selection(repo, monkeypatch):
    """时间可行但预算不足时保留班次并单独报告，不清空原选择。"""
    req = requirements(budget_mode="known", budget=200, budget_scope="total")
    rt = runtime(repo, req)
    offers = {
        "outbound": [offer("outbound", "G1", AT.replace(hour=7), AT.replace(hour=13), 900)],
        "return": [offer("return", "G2", AT.replace(hour=20), AT.replace(hour=21, minute=30), 900)],
    }
    settings = Settings(_env_file=None, offline_demo=True)
    agent = TransportAgent(settings, rt)
    agent.service.provider = SimpleNamespace(mode="synthetic", fixture=False,
                                             search=lambda direction, bound: offers[direction])
    bundle = agent.plan(req)
    assert bundle.outbound and bundle.inbound
    assert any(item["code"] == "budget_insufficient_transport" for item in bundle.failures)
    assert any("不宣称满足预算" in warning for warning in bundle.warnings)
    assert bundle.budget_status["over_budget"] is True
    assert bundle.budget_status["within_budget"] is False


def test_same_train_keeps_hard_seat_and_sleeper_in_calculation_pool(repo):
    """同班次硬座/卧铺去重必须保留两种使用价值。"""
    req = requirements(max_transfers=0)
    rt = runtime(repo, req)
    service = TransportService(rt.settings, rt)
    hard = offer("outbound", "K1", AT, AT + timedelta(hours=12), 100, cabin="硬座")
    sleeper = offer("outbound", "K1", AT, AT + timedelta(hours=12), 280, cabin="硬卧")
    options = service._combine([hard, sleeper], req, "outbound")
    assert len(options) == 2
    assert {option.segments[0].cabin for option in options} == {"硬座", "硬卧"}


def test_pool_retains_same_station_transfer_despite_cheaper_cross_station_cabins(repo):
    from app.domain.models import TransportOption
    from app.tools.transport_service import station_change_count
    req = requirements(max_transfers=1)
    rt = runtime(repo, req)
    svc = TransportService(rt.settings, rt)
    def option(index, *, same=False):
        first = offer('outbound', 'K1', AT, AT + timedelta(hours=1), 10)
        second = offer('outbound', 'K2', AT + timedelta(hours=4), AT + timedelta(hours=7), 90)
        first.to_station = '中转站' if same else '中转郊县站'
        second.from_station = '中转'
        return TransportOption(id=f'option-{index}', direction='outbound', segments=[first, second],
                               group_price=100 + index, total_minutes=420, transfers=1)
    cheap = [option(i) for i in range(60)]
    same = option(100, same=True)
    assert station_change_count(cheap[0]) == 1
    assert station_change_count(same) == 0  # 同一铁路站名是否带“站”不产生跨站换乘。
    pool = svc._prune_pool([*cheap, same])
    assert len(pool) == rt.settings.max_transport_pool
    assert same.id in {o.id for o in pool}
    assert cheap[0].id in {o.id for o in pool}


def test_calculation_pool_finds_a_pair_outside_the_displayed_candidates(repo):
    """展示数量不决定计算范围：展示外的组合仍可被选中。"""
    req = requirements(earliest_departure="2026-11-06T03:30")
    rt = runtime(repo, req)
    service = TransportService(rt.settings, rt)
    # 只有最贵但不最快的一班能在返程离店前到达酒店；它不会进入按价格/耗时挑选的展示名单。
    outbound = [
        offer("outbound", "G0", AT.replace(hour=10), AT.replace(hour=16), 100),
        offer("outbound", "G1", AT.replace(hour=9), AT.replace(hour=15), 110),
        offer("outbound", "G2", AT.replace(hour=8), AT.replace(hour=14), 120),
        offer("outbound", "G5", AT.replace(hour=5), AT.replace(hour=11), 130),
        offer("outbound", "G6", AT.replace(hour=8, minute=30), AT.replace(hour=13), 900),
    ]
    inbound = [offer("return", "R1", AT.replace(hour=13, minute=30), AT.replace(hour=14, minute=30), 200)]
    settings = Settings(_env_file=None, offline_demo=True, max_transport_candidates=3, max_transport_pool=40)
    agent = TransportAgent(settings, rt)
    agent.service.provider = SimpleNamespace(
        mode="synthetic", fixture=False,
        search=lambda direction, bound: outbound if direction == "outbound" else inbound,
    )
    bundle = agent.plan(req)
    plan = bundle.outbound_plan
    assert len(plan.candidates) > len(plan.options) <= 3
    assert bundle.outbound is not None
    displayed = {option.id for option in plan.options}
    assert bundle.outbound.id not in displayed
    assert bundle.outbound.segments[0].code == "G5"


def test_departure_access_leaves_checkin_buffer_before_departure():
    """家→站结束于进站缓冲开始，离家时间扣除了路程与提前量。"""
    departure = datetime(2026, 11, 6, 13, 10)
    leg = offer("outbound", "MF8056", departure, departure + timedelta(hours=3), 800, mode="flight")
    timeline = outbound_timeline([leg])
    assert timeline.leave_home is not None
    access = next(step for step in timeline.steps if step["kind"] == "access")
    checkin = next(step for step in timeline.steps if step["kind"] == "checkin")
    assert access["end"] == checkin["start"]
    assert checkin["end"] == departure
    assert timeline.leave_home < access["end"] <= departure - timedelta(minutes=30)


def test_cross_city_return_cannot_default_to_thirty_minutes():
    """跨城到站且无路线依据时，不推算到家时间，并给出需要补查的结构化缺口。"""
    departure = datetime(2026, 11, 8, 18, 0)
    leg = offer("return", "K2", departure, departure + timedelta(hours=2), 200)
    timeline = return_timeline([leg], home=TransferPlan(cross_city=True))
    assert timeline.arrive_home is None
    assert any(item["code"] == "intercity_home_transfer_unverified" and item["severity"] == "error"
               for item in timeline.pending)
    # 拿到真实跨城路线后按时长重算，而不是沿用市内 30 分钟。
    resolved = return_timeline([leg], home=TransferPlan(minutes=95, verified=True, cross_city=True,
                                                        note="高德路线 62 公里"))
    assert resolved.arrive_home == leg.arrive + timedelta(minutes=10 + 95)
    assert not [item for item in resolved.pending if item["severity"] == "error"]
    # 酒店到车站的那一端仍是市内估算，与跨城末段分开记录。
    assert [item["code"] for item in resolved.pending] == ["hotel_departure_transfer_estimated"]


def test_overnight_transport_splits_main_leg_across_dates():
    """夜车跨午夜时干线步骤保留跨日区间，由规划按日期拆分显示。"""
    departure = datetime(2026, 11, 6, 22, 0)
    leg = offer("outbound", "Z1", departure, departure + timedelta(hours=11), 243)
    timeline = outbound_timeline([leg])
    main = next(step for step in timeline.steps if step["kind"] == "main")
    assert main["start"].date() != main["end"].date()
    assert main["end"] - main["start"] == timedelta(hours=11)


def test_price_and_transfer_gaps_become_routed_validation_issues():
    """票价不完整/跨城缺口进入核验问题，并带上责任模块与证据状态。"""
    req = requirements()
    from app.domain.models import TransportOption
    option = TransportOption(
        direction="return", segments=[offer("return", "K2", AT, AT + timedelta(hours=2), 200)],
        group_price=400, price_status="fare_only", price_complete=False, bookable=False,
        availability_status="unknown",
        verification_pending=[{"code": "intercity_home_transfer_unverified", "severity": "error",
                               "message": "缺末段接驳"}],
    )
    evidence = Evidence(id="ev_transport", kind="transport", title="返程", status="ok",
                        payload={"option": option.model_dump(mode="json")})
    item = ItineraryItem(type=ItemType.TRANSPORT, title="返程：K2", start=AT, end=AT + timedelta(hours=2),
                         evidence_ids=["ev_transport"], system=True)
    day = DayPlan(date=AT.date(), day_index=0, items=[item], window_start=AT, window_end=AT + timedelta(hours=8))
    issues = validate_itinerary(req, [day], build_budget(req, [day], None, option), [evidence],
                                windows={0: (day.window_start, day.window_end)})
    by_code = {issue.code: issue for issue in issues}
    assert by_code["intercity_transfer_unverified"].severity == Severity.ERROR
    assert by_code["intercity_transfer_unverified"].owner == "transport"
    assert by_code["intercity_transfer_unverified"].evidence_state == "missing"
    assert by_code["transport_price_incomplete"].owner == "transport"
    assert by_code["transport_price_incomplete"].evidence_state == "missing"


@pytest.mark.parametrize("field,expected", [
    ("interests", False), ("budget", False), ("start_date", True), ("travelers", True),
    ("destination_city", True),
])
def test_recalc_scope_only_requeries_transport_when_dependencies_change(field, expected):
    from app.domain.condition_updates import recalc_scope
    assert recalc_scope([field])["transport"] is expected
