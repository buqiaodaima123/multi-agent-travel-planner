"""市内公共交通、费用预留和候选展示的业务回归，不访问外部服务。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.agents.coordinator import _extract_patch
from app.agents.research import ResearchResult
from app.config import Settings
from app.domain.models import DayPlan, Evidence, FactType, GeoPoint, ItineraryItem, RouteLeg, Trip, TripRequirements
from app.domain.recommendations import recommendation_view
from app.domain.rules import build_budget
from app.errors import ToolError
from app.tools.amap import AmapClient
from app.tools.base import RunContext
from app.tools.local_routes import enrich_local_routes, select_local_route


HOTEL = GeoPoint(name="测试酒店", lat=39.9, lon=116.4)
SIGHT = GeoPoint(name="测试景点", lat=39.94, lon=116.42)
AT = datetime(2026,11,6,9)


class Map:
    source_url = "https://example.test/map"
    def transit_route(self, origin, destination, city, departure):
        return RouteLeg(from_name=origin.name,to_name=destination.name,mode="transit",minutes=25,
                        cost_estimate=3,fact_type=FactType.TOOL_FACT,instructions=["测试站A → 测试站B：测试地铁线"])
    def walking_route(self, origin, destination):
        return RouteLeg(from_name=origin.name,to_name=destination.name,mode="walk",minutes=10,distance_km=.6,
                        fact_type=FactType.TOOL_FACT)
    def driving_route(self, origin, destination):
        return RouteLeg(from_name=origin.name,to_name=destination.name,mode="taxi",minutes=12,
                        cost_estimate=20,fact_type=FactType.TOOL_FACT)


def request():
    return TripRequirements(destination_city="北京",travelers={"adults":2},hotel={"location":HOTEL},local_transport_preference="public")


def test_public_route_counts_each_traveler_once_and_keeps_taxi_comparison():
    leg = select_local_route(Map(),request(),HOTEL,SIGHT,AT)
    assert leg.mode == "transit" and leg.cost_estimate == 6
    assert "测试地铁线" in leg.instructions[0] and leg.alternatives[0]["mode"] == "taxi"


def test_short_walk_costs_zero_and_transit_failure_stays_explicit():
    leg = select_local_route(Map(),request(),HOTEL,GeoPoint(name="附近",lat=39.901,lon=116.4),AT)
    assert leg.mode == "walk" and leg.cost_estimate == 0
    class Unavailable(Map):
        def transit_route(self,*args):
            raise ToolError("amap_no_transit","当前时段没有可用公交路线")
    leg = select_local_route(Unavailable(),request(),HOTEL,SIGHT,AT)
    assert leg.mode == "taxi" and any("公交地铁查询未完成" in line for line in leg.instructions)


def test_route_enrichment_persists_instructions_and_roundtrip_budget(repo):
    req=request()
    trip=repo.create_trip(Trip(requirements=req));repo.create_run("local_test",trip.id,"real","v2")
    runtime=RunContext(repo,trip.id,"local_test",settings=Settings(_env_file=None))
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=8),items=[
        ItineraryItem(type="sight",title="测试景点",start=AT+timedelta(minutes=30),end=AT+timedelta(hours=2),location=SIGHT)])
    research=ResearchResult()
    enrich_local_routes(req,[day],research,runtime,Map())
    transfers=[i for i in day.items if i.type == "transfer"]
    assert len(transfers)==2 and sum(i.cost for i in transfers)==12
    assert all("公交/地铁" in i.title and "测试地铁线" in i.notes for i in transfers)
    assert len(research.evidence)==2 and all(i.evidence_ids for i in transfers)
    assert build_budget(req,[day],None,None).local_transport == 12
    assert all(a.end <= b.start for a,b in zip(day.items,day.items[1:]))


def test_route_enrichment_does_not_change_other_days_or_locked_activity(repo):
    req=request();trip=repo.create_trip(Trip(requirements=req));repo.create_run("locked",trip.id,"real","v2")
    runtime=RunContext(repo,trip.id,"locked")
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=8),items=[
        ItineraryItem(type="sight",title="已锁定",start=AT,end=AT+timedelta(hours=1),location=SIGHT,locked=True)])
    before=day.model_dump()
    enrich_local_routes(req,[day],ResearchResult(),runtime,Map(),scope=[1])
    assert day.model_dump()==before
    enrich_local_routes(req,[day],ResearchResult(),runtime,Map())
    assert next(i for i in day.items if i.locked).start == AT


def test_hotel_rest_without_location_has_both_actual_return_and_onward_routes(repo):
    req=request();trip=repo.create_trip(Trip(requirements=req));repo.create_run('rest-route',trip.id,'real','v2')
    runtime=RunContext(repo,trip.id,'rest-route')
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=9),items=[
        ItineraryItem(type='meal',title='午餐',start=AT,end=AT+timedelta(hours=1),location=SIGHT),
        ItineraryItem(type='rest',title='回酒店休息',start=AT+timedelta(hours=1),end=AT+timedelta(hours=2)),
        ItineraryItem(type='sight',title='继续游览',start=AT+timedelta(hours=3),end=AT+timedelta(hours=4),location=SIGHT)])
    research=ResearchResult()
    enrich_local_routes(req,[day],research,runtime,Map())
    rest=next(i for i in day.items if i.title=='回酒店休息')
    assert rest.location==HOTEL
    assert len([i for i in day.items if i.route_key])==4
    assert all(a.end<=b.start for a,b in zip(day.items,day.items[1:]))
    before=day.model_dump()
    enrich_local_routes(req,[day],research,runtime,Map())
    assert day.model_dump()==before


def test_ordinary_rest_stays_at_previous_activity_and_locked_rest_is_preserved(repo):
    req=request();trip=repo.create_trip(Trip(requirements=req));repo.create_run('local-rest',trip.id,'real','v2')
    runtime=RunContext(repo,trip.id,'local-rest')
    rest=ItineraryItem(type='rest',title='原地休息',start=AT+timedelta(hours=2),end=AT+timedelta(hours=3))
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=9),items=[
        ItineraryItem(type='sight',title='游览',start=AT+timedelta(hours=1),end=AT+timedelta(hours=2),location=SIGHT),rest])
    enrich_local_routes(req,[day],ResearchResult(),runtime,Map())
    assert next(i for i in day.items if i.id==rest.id).location==SIGHT
    assert len([i for i in day.items if i.route_key])==2
    rest.locked=True;rest.title='酒店休息'
    day.items=[rest]
    enrich_local_routes(req,[day],ResearchResult(),runtime,Map())
    assert next(i for i in day.items if i.locked).model_dump()==rest.model_dump()


def test_unknown_tickets_are_reserved_but_verified_free_is_zero():
    req=request()
    unknown=ItineraryItem(type="sight",title="未知",start=AT,end=AT+timedelta(hours=1),cost_note="票价未核验，未计入预算")
    free=ItineraryItem(type="sight",title="已核验免费",start=AT+timedelta(hours=2),end=AT+timedelta(hours=3),cost=0,cost_note="门票按人数合计")
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=8),items=[unknown,free])
    budget=build_budget(req,[day],None,None)
    assert budget.tickets == 120 and unknown.cost == 120 and free.cost == 0
    assert "门票" in budget.estimated_categories and budget.estimate_low < budget.estimate_high
    assert any("已计入估算预留" in reason for reason in budget.incomplete_reasons)
    assert build_budget(req,[day],None,None).tickets == 120


def test_amap_transit_parser_uses_bus_stops_and_actual_price(monkeypatch):
    client=AmapClient("test-key")
    monkeypatch.setattr(client,"_request",lambda path,params:{"route":{"transits":[{"duration":"1800","cost":"4","distance":"5000",
        "segments":[{"walking":{"distance":"120"},"bus":{"buslines":[{"name":"测试2号线","departure_stop":{"name":"甲站"},"arrival_stop":{"name":"乙站"},"via_num":"3"}]}}]}]}})
    leg=client.transit_route(HOTEL,SIGHT,"北京",AT)
    assert leg.minutes == 30 and leg.cost_estimate == 4 and leg.mode == "transit"
    assert any("甲站 → 乙站" in line and "测试2号线" in line for line in leg.instructions)


def test_recommendations_use_full_evidence_despite_later_transport_records():
    req=request()
    evidence=[Evidence(kind="restaurant",title="真实候选",status="ok",payload={"name":"真实候选","location":{"address":"测试路1号"}})]
    evidence += [Evidence(kind="transport",title=str(n)) for n in range(100)]
    result=recommendation_view(req,{},evidence)
    assert result["restaurants"][0]["name"] == "真实候选"
    assert "未查实时菜单" in result["restaurants"][0]["price_note"]
    assert _extract_patch("市内公交地铁优先",req)["local_transport_preference"] == "public"


def test_cheap_train_cabins_do_not_hide_flights(repo):
    from app.domain.models import TransportOffer
    from app.tools.transport_service import TransportService
    req=TripRequirements(origin_city="哈尔滨",destination_city="北京",start_date=AT.date(),end_date=AT.date()+timedelta(days=2),
                         earliest_departure=AT.replace(hour=5),latest_return=AT.replace(hour=22)+timedelta(days=2))
    trip=repo.create_trip(Trip(requirements=req));repo.create_run("diversity",trip.id,"real","v2")
    settings=Settings(_env_file=None,offline_demo=False,max_transport_candidates=8)
    runtime=RunContext(repo,trip.id,"diversity",settings=settings)
    offers=[TransportOffer(code="G1",mode="train",cabin=str(n),depart=AT,arrive=AT+timedelta(hours=6),
        from_city=req.origin_city,to_city=req.destination_city,price_per_person=100+n,quote_price_basis="adult",
        seats_available=9,availability_status="available") for n in range(12)]
    offers.append(TransportOffer(code="CA1",mode="flight",depart=AT,arrive=AT+timedelta(hours=2),
        from_city=req.origin_city,to_city=req.destination_city,price_per_person=600,quote_price_basis="adult",
        seats_available=9,availability_status="available"))
    service=TransportService(settings,runtime)
    service.provider=SimpleNamespace(mode="synthetic",fixture=False,search=lambda direction,req:offers)
    plan,_=service.search(req,"outbound")
    assert {s.mode for o in plan.options for s in o.segments} == {"train","flight"}
    assert sum(o.segments[0].code=="G1" for o in plan.options)==1


def test_last_day_baggage_and_return_transfer_cannot_run_past_leave_hotel():
    from app.domain.rules import validate_itinerary
    req=TripRequirements(start_date=AT.date(),end_date=AT.date(),budget_mode="estimate")
    item=ItineraryItem(type="rest",title="回酒店取行李",start=AT+timedelta(hours=3),end=AT+timedelta(hours=4))
    day=DayPlan(date=AT.date(),day_index=0,window_start=AT,window_end=AT+timedelta(hours=3),items=[item])
    budget=build_budget(req,[day],None,None)
    issues=validate_itinerary(req,[day],budget,[],windows={0:(day.window_start,day.window_end)})
    assert any(i.code=="outside_playable_window" and i.item_id==item.id for i in issues)
