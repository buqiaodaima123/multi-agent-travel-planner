from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.agents.research import ResearchAgent
from app.agents.planner import PlannerAgent
from app.config import Settings
from app.domain.models import FactType, GeoPoint, PoiInfo, TripRequirements, WeatherDay, Trip
from app.errors import ToolError
from app.tools.amap import AmapClient
from app.tools.base import RunContext
from app.tools.transport_service import MCPTransportProvider, TransportService, _min_connection, estimate_leg
from app.tools.fixtures import fixture_transport_offers
from tests.helpers import FULL_REQ


def request_for(origin="北京", destination="成都"):
    data = deepcopy(FULL_REQ)
    data.update(origin_city=origin, destination_city=destination)
    data["hotel"] = {"booked": False}
    return TripRequirements.model_validate(data)


def runtime_for(repo):
    if not repo.get_trip("trip_generic"):
        repo.create_trip(Trip(id="trip_generic"))
    repo.create_run("run_generic", "trip_generic", "real", "v2")
    return RunContext(repo, "trip_generic", "run_generic")


class LocalMapDouble:
    """只验证工具调用契约；这些固定坐标和内容不是在线查询结果。"""

    def __init__(self, city, coordinates):
        self.city = city
        self.coordinates = coordinates
        self.calls = []

    def poi_search(self, keyword, city, limit=8):
        self.calls.append(("poi", city))
        assert city == self.city
        lat, lon = self.coordinates
        return [
            PoiInfo(name=f"{city}测试景点{index}", location=GeoPoint(
                name=f"{city}测试景点{index}", lat=lat + index * .01, lon=lon
            ), category="博物馆", indoor=True, ticket_price=None)
            for index in range(2)
        ]

    def weather(self, city, dates):
        self.calls.append(("weather", city))
        assert city == self.city
        return [WeatherDay(date=d, condition="未知", note="契约测试，未查询在线天气") for d in dates]

    def geocode(self, address, city):
        self.calls.append(("geocode", city))
        assert city == self.city
        raise ToolError("amap_no_result", "测试酒店地址无法定位")


@pytest.mark.parametrize("message,origin,destination,days", [
    ("两人从北京去成都玩五天", "北京", "成都", 5),
    ("从广州到西安七天", "广州", "西安", 7),
    ("从南京去青岛2天", "南京", "青岛", 2),
    ("从北京出发，目的地是重庆，玩六天", "北京", "重庆", 6),
])
def test_city_and_duration_come_from_user_input(service, message, origin, destination, days):
    view = service.create_trip(message=message, requirements={})
    req = view["requirements"]
    assert (req["origin_city"], req["destination_city"], req["duration_days"]) == (origin, destination, days)
    assert req["hubs"] == []
    assert not req["hotel"]["booked"]
    assert req["hotel"]["location"] is None
    questions = " ".join(view["pending_action"]["data"]["questions"])
    assert "这次想去哪个城市" not in questions
    assert "杭州" not in questions


@pytest.mark.parametrize("city,coordinates", [("成都", (30.67, 104.06)), ("西安", (34.26, 108.95))])
def test_research_queries_current_city_and_never_invents_hotel_location(repo, store, city, coordinates):
    req = request_for(destination=city)
    req.hotel.address = "无法定位的测试酒店"
    map_double = LocalMapDouble(city, coordinates)
    agent = ResearchAgent(Settings(_env_file=None, offline_demo=False), store, map_double)
    result = agent.run(req, runtime_for(repo))
    assert result.pois and all(city in poi.name for poi in result.pois)
    assert req.hotel.location is None
    assert all(call_city == city for _, call_city in map_double.calls)
    assert any(e.failure_code == "hotel_location_unavailable" for e in result.evidence)
    assert len(result.routes) == 2  # 仅两个有坐标景点之间的路线，不含捏造的酒店位置。
    for key in result.routes:
        assert "酒店" not in key and "西湖" not in key
    assert all("杭州" not in ev.query for ev in result.evidence)


@pytest.mark.parametrize("origin,destination", [("北京", "成都"), ("广州", "西安"), ("哈尔滨", "杭州")])
def test_real_mode_without_transport_returns_failure_instead_of_fixture(repo, origin, destination):
    settings = Settings(_env_file=None, offline_demo=False, transport_provider="fixture")
    service = TransportService(settings, runtime_for(repo))
    plan, evidence = service.search(request_for(origin, destination), "outbound")
    assert settings.effective_transport_provider == "unconfigured"
    assert plan.provider_mode == "unconfigured" and not plan.fixture
    assert plan.options == []
    assert plan.failures[0]["code"] == "transport_not_configured"
    assert all(ev.status.value == "failed" and ev.fact_type != FactType.FIXTURE for ev in evidence)


def test_missing_coordinates_cannot_be_treated_as_a_short_route():
    with pytest.raises(ToolError, match="缺少坐标"):
        estimate_leg(GeoPoint(name="酒店"), GeoPoint(name="景点", lat=34.26, lon=108.95))


def test_fixture_connection_shortcut_does_not_apply_to_real_stations():
    req = TripRequirements.model_validate(FULL_REQ)
    offers = fixture_transport_offers("outbound", req)
    first = next(offer for offer in offers if offer.code == "MU5142")
    second = next(offer for offer in offers if offer.code == "G7503")
    assert _min_connection(first, second) == 90
    assert _min_connection(
        first.model_copy(update={"fact_type": FactType.TOOL_FACT}),
        second.model_copy(update={"fact_type": FactType.TOOL_FACT}),
    ) == 150
    assert _min_connection(
        first.model_copy(update={"to_station": "上海浦东国际机场"}), second
    ) == 150


def test_explicit_hub_restriction_is_respected(settings, repo):
    req = TripRequirements.model_validate(FULL_REQ)
    req.hubs = ["南京"]
    service = TransportService(settings, runtime_for(repo))
    plan, _ = service.search(req, "outbound")
    assert plan.options
    assert all(option.transfers == 0 for option in plan.options + plan.rejected)


def test_map_consumption_field_is_not_a_ticket_price(monkeypatch):
    client = AmapClient("contract-test-key")
    monkeypatch.setattr(client, "_request", lambda *args: {"pois": [{
        "name": "成都测试景点", "location": "104.06,30.67", "biz_ext": {"cost": "88"}
    }]})
    poi = client.poi_search("景点", "成都")[0]
    assert poi.ticket_price is None


@pytest.mark.parametrize("mode,tool_name", [("train", "searchTrainTickets"), ("flight", "getFlightPriceByCities")])
def test_mcp_query_obeys_city_direction_date_and_mode(repo, mode, tool_name):
    """通过官方 SDK 协议替身验证返程映射，不再模拟已经移除的猜字段适配器。"""
    from tests.test_mcp_transport import MCPServer, invoke
    server = MCPServer()
    req = request_for()
    req.allowed_modes = [mode]
    result, _ = invoke(repo, server, req=req, direction="return")
    assert result.ok and len(server.calls) == 1 and server.calls[0][0] == tool_name
    expected = {"CTU", "BJS"} if mode == "flight" else {"成都", "北京"}
    assert set(server.calls[0][1].values()) >= expected | {req.end_date.isoformat()}
    assert result.data["offers"][0]["from_city"] == "成都"
    assert result.data["offers"][0]["to_city"] == "北京"


def test_guide_retrieval_uses_current_destination(service, guide_service, store, monkeypatch):
    req = request_for()
    created = service.create_trip(message="", requirements=req.model_dump(mode="json"))
    trip_id = created["trip"]["id"]
    # 长攻略走检索路径；短攻略现在通过独立的全文阅读接口评审。
    doc = service.add_document(trip_id, title="成都参考攻略", content="成都旅行背景。" * 100 + "\nDay 1\n14:00 成都测试景点。")
    windows = {0: (datetime(2026, 11, 6, 10), datetime(2026, 11, 6, 20))}
    monkeypatch.setattr(guide_service, "_context", lambda *args: (windows, []))
    queries = []
    retrieve = store.retrieve

    def capture(trip_id, query, **kwargs):
        queries.append(query)
        return retrieve(trip_id, query, **kwargs)

    monkeypatch.setattr(store, "retrieve", capture)
    review = guide_service.review(trip_id, doc["id"])
    assert queries and all("成都" in query and "杭州" not in query for query in queries)
    assert review.citations


def test_offline_restaurant_samples_do_not_leak_into_other_cities(settings):
    planner = PlannerAgent(settings, SimpleNamespace(available=False))
    req = request_for()
    start = datetime(2026, 11, 6, 12)
    meal = planner._meal(req, 0, start.date(), "午餐", start, start + timedelta(hours=1))
    assert meal.title == "午餐：餐厅待选择"
    assert meal.fact_type == FactType.MODEL_ESTIMATE
