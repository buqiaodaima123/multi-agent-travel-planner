"""动态编码查询的业务验收；所有地点与供应商结果使用协议替身，不访问网络。"""
import httpx
import pytest

from app.config import Settings
from app.errors import ToolError
from app.tools.aviation_locations import AviationLocationResolver,flight_location


def city(name,code,country="CN",**extra):
    return {"type":"city","name":name,"code":code,"country_code":country,**extra}


def resolver(rows):
    calls=[]
    def handle(request):
        calls.append(request)
        return httpx.Response(200,json=rows(request) if callable(rows) else rows)
    return AviationLocationResolver(transport=httpx.MockTransport(handle),cache={}),calls


def test_station_query_requires_airport_identity_even_when_city_shares_the_code():
    lookup,calls=resolver([city('合成市','ABC'),{'type':'airport','code':'ABC','name':'合成机场','city_code':'ABC'}])
    assert lookup.resolve('ABC').kind=='city'
    assert lookup.resolve('ABC',required_kind='airport').name=='合成机场'
    assert calls[-1].url.params.get_list('types[]')==['airport']


def test_required_airport_name_uses_exact_name_before_ambiguity():
    lookup,_=resolver([{'type':'airport','code':'AAA','name':'指定机场','city_code':'AAA'},
                       {'type':'airport','code':'BBB','name':'指定机场附近机场','city_code':'BBB'}])
    assert lookup.resolve('指定机场',required_kind='airport').code=='AAA'


@pytest.mark.parametrize("query,code,country",[("武汉","WUH","CN"),("东京","TYO","JP"),
    ("纽约","NYC","US"),("从未硬编码的航空地点","ZZZ","XY")])
def test_city_codes_come_from_response_without_any_local_city_list(query,code,country):
    lookup,calls=resolver([city(query,code,country)])
    result=flight_location(query,Settings(_env_file=None),lookup)
    assert result.city_code==code and result.country_code==country
    assert calls[0].url.params["term"]==query and calls[0].url.params.get_list("types[]")==["city"]
    assert result.source_url and result.retrieved_at


def test_city_scope_keeps_multi_airport_city_and_uses_cache():
    lookup,calls=resolver([city("上海","SHA"),{"type":"airport","name":"浦东机场","code":"PVG","city_code":"SHA"}])
    result=lookup.resolve("上海市")
    assert result.kind=="city" and result.city_code=="SHA"
    result.name="外部修改不能污染缓存"
    assert lookup.resolve(" 上海 ").name=="上海" and len(calls)==1


def test_explicit_airport_keeps_city_for_fares_and_airport_for_filtering():
    lookup,calls=resolver([{"type":"airport","code":"PVG","name":"上海浦东国际机场","city_code":"SHA","city_name":"上海"}])
    result=lookup.resolve("PVG")
    assert result.kind=="airport" and result.code=="PVG" and result.city_code=="SHA"


def test_same_name_cities_ask_for_region_instead_of_picking_first():
    lookup,_=resolver([city("Springfield","SGF","US",state_code="MO"),city("Springfield","SPI","US",state_code="IL")])
    with pytest.raises(ToolError) as error:lookup.resolve("Springfield")
    assert error.value.code=="aviation_location_ambiguous"
    assert "SGF" in error.value.message and "SPI" in error.value.message


def test_exact_city_match_excludes_fuzzy_neighbor_without_fabricating_code():
    lookup,_=resolver([city("剑桥湾镇","YCB","CA"),city("剑桥","CBG","GB")])
    assert lookup.resolve("剑桥").city_code=="CBG"
    empty,_=resolver([])
    with pytest.raises(ToolError) as error:empty.resolve("不存在的航空城市")
    assert error.value.code=="aviation_location_not_found"


def test_lookup_outage_is_distinct_from_no_matching_location():
    def unavailable(request):raise httpx.ConnectTimeout("test timeout")
    lookup=AviationLocationResolver(transport=httpx.MockTransport(unavailable),cache={})
    with pytest.raises(ToolError) as error:lookup.resolve("上海")
    assert error.value.code=="aviation_location_unavailable"


def test_existing_explicit_deployment_override_remains_optional():
    lookup,calls=resolver([])
    result=flight_location("上海",Settings(_env_file=None,tripmate_city_codes={"上海":"SHA"}),lookup)
    assert result.city_code=="SHA" and calls==[]


def test_mcp_fares_follow_dynamic_resolution_and_keep_lookup_source(repo):
    from tests.test_mcp_transport import MCPServer,invoke,request
    lookup,calls=resolver(lambda r:[city("北京","BJS")] if r.url.params["term"]=="北京" else [city("成都","CTU")])
    server=MCPServer()
    result,_=invoke(repo,server,req=request(),tripmate_city_codes={},location_resolver=lookup)
    assert result.ok and server.calls[0][1]["dep_city"]=="BJS" and server.calls[0][1]["arr_city"]=="CTU"
    assert len(calls)==2 and len(result.data["location_lookups"])==2


def test_ambiguous_flight_location_does_not_send_a_paid_fare_request(repo):
    from tests.test_mcp_transport import MCPServer,invoke,request
    lookup,_=resolver([city("Springfield","SGF","US"),city("Springfield","SPI","US")])
    req=request();req.origin_city="Springfield";req.allowed_modes=["flight"]
    server=MCPServer()
    result,_=invoke(repo,server,req=req,tripmate_city_codes={},location_resolver=lookup)
    assert not result.ok and server.calls==[]
    assert result.data["failures"][0]["code"]=="aviation_location_ambiguous"


def test_explicit_airport_filters_other_airports_after_city_fare_lookup(repo):
    import json
    from tests.test_mcp_transport import MCPServer,invoke,request,row
    lookup,_=resolver(lambda r:[{"type":"airport","name":"浦东机场","code":"PVG","city_code":"SHA"}]
                      if r.url.params["term"]=="PVG" else [city("成都","CTU")])
    req=request();req.origin_city="PVG";req.allowed_modes=["flight"]
    server=MCPServer(failures={"getFlightPriceByCities":json.dumps({"items":[row(**{"from":"PVG"}),row(**{"from":"SHA","number":"XX2002"})]})})
    result,_=invoke(repo,server,req=req,tripmate_city_codes={},location_resolver=lookup)
    assert result.ok and server.calls[0][1]["dep_city"]=="SHA"
    assert len(result.data["offers"])==1 and result.data["offers"][0]["from_station"]=="PVG"


def test_expired_public_location_cache_is_refreshed(monkeypatch):
    from app.tools import aviation_locations
    clock=[0]
    monkeypatch.setattr(aviation_locations,"monotonic",lambda:clock[0])
    lookup,calls=resolver([city("上海","SHA")])
    lookup.resolve("上海");clock[0]=aviation_locations.CACHE_SECONDS+1
    lookup.resolve("上海")
    assert len(calls)==2


def test_ambiguity_is_presented_as_a_question_not_a_failed_schedule():
    from app.agents.transport import TransportBundle,failure_presentation
    from app.domain.models import TransportPlan
    failure={"code":"aviation_location_ambiguous","message":"请选择 Springfield（SGF）还是 Springfield（SPI）"}
    result=failure_presentation(TransportBundle(outbound_plan=TransportPlan(direction="outbound",failures=[failure]),
        return_plan=TransportPlan(direction="return"),failures=[failure]))
    assert result["type"]=="clarification" and result["questions"]==[failure["message"]]


def test_workflow_stops_for_location_clarification_before_planner(workflow,repo,monkeypatch):
    from app.agents.transport import TransportAgent,TransportBundle
    from app.domain.models import Trip,TripRequirements,TransportPlan
    from tests.helpers import FULL_REQ
    failure={"code":"aviation_location_ambiguous","message":"请选择城市及国家/地区"}
    bundle=TransportBundle(outbound_plan=TransportPlan(direction="outbound",failures=[failure]),
        return_plan=TransportPlan(direction="return"),failures=[failure])
    monkeypatch.setattr(TransportAgent,"plan",lambda *args,**kwargs:bundle)
    req=TripRequirements.model_validate(FULL_REQ);trip=repo.create_trip(Trip(requirements=req))
    repo.create_run("location_clarification",trip.id,"offline_demo","v2")
    state={"trip_id":trip.id,"run_id":"location_clarification","requirements":req.model_dump(mode="json")}
    update=workflow.transport_node(state)
    assert workflow._route_transport({**state,**update})=="end"
    saved=repo.require_trip(trip.id)
    assert saved.stage.value=="collecting" and saved.pending_action["type"]=="clarification"
    assert saved.pending_action["data"]["questions"]==[failure["message"]]
