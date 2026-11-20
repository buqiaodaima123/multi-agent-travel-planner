"""全国链路的合成场景验收：不是全国实网班次或价格的覆盖证明。"""
from datetime import datetime,timedelta
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.domain.models import (Trip,TripRequirements,TransportOffer,TransportQueryResult,TransportPlan,
    GeoPoint,RouteLeg,HotelQuote,now_local)
from app.errors import ToolError
from app.tools.base import RunContext
from app.tools.national_locations import Location
from app.tools.surface_access import SurfaceAccess
from app.tools.transport_service import TransportService
from app.tools.candidate_catalog import candidates_page
from app.agents.transport import TransportBundle


def requirements(**patch):
    data=dict(origin_city='小城',destination_city='目的地',start_date='2026-11-06',end_date='2026-11-08',
        earliest_departure='2026-11-06T07:00',latest_return='2026-11-08T23:00',travelers={'adults':1})
    data.update(patch)
    return TripRequirements.model_validate(data)


def service_for(repo,req):
    settings=Settings(_env_file=None,max_transport_candidates=3,max_transport_pool=40)
    trip=repo.create_trip(Trip(requirements=req))
    repo.create_run('nationwide',trip.id,'real','v2')
    runtime=RunContext(repo,trip.id,'nationwide',settings=settings)
    return TransportService(settings,runtime)


def offer(left='枢纽',right='目的地',day=6,**patch):
    data=dict(mode='flight',code='SYN001',from_city=left,to_city=right,from_station=left+'机场',
        to_station=right+'机场',depart=datetime(2026,11,day,10),arrive=datetime(2026,11,day,12),
        price_per_person=100,seats_available=10,availability_status='available',fact_type='tool_fact')
    data.update(patch)
    return TransportOffer(**data)


class GroundMap:
    source_url='https://example.test/routes'
    def geocode(self,name,city):return GeoPoint(name=name,lat=30.2,lon=120.2)
    def driving_route(self,a,b):
        return RouteLeg(from_name=a.name,to_name=b.name,mode='taxi',minutes=70,distance_km=80,
                        cost_estimate=120,fact_type='tool_fact')


def connectors(req,settings,offers,side='origin',client=None):
    node=Location('a','小城市','district',lat=30,lon=120)
    hub=Location('b','枢纽市','city',lat=30.2,lon=120.2)
    return SurfaceAccess(settings,client=client or GroundMap())(req,node,hub,offers,side)


@pytest.mark.parametrize('mode',['flight','train'])
def test_city_without_direct_port_uses_separate_real_ground_access(repo,mode):
    req=requirements();service=service_for(repo,req)
    quote=offer(mode=mode)
    links=connectors(req,service.settings,[quote])
    options=service._combine([quote],req,'outbound',surface_connectors=links)
    assert len(options)==1
    result=options[0]
    assert result.segments[0].from_city=='枢纽' and result.origin_connector.requested_city=='小城市'
    assert result.departure_time==quote.depart and result.city_departure_time<quote.depart
    assert sum(s.cost for s in result.door_to_door)==120
    assert not service._combine([quote],req,'outbound')  # 不能把枢纽冒充原城市。


def test_ground_fare_is_group_cost_once_and_unknown_stays_incomplete(repo):
    req=requirements(travelers={'adults':5});service=service_for(repo,req);quote=offer()
    link=connectors(req,service.settings,[quote])[0]
    assert link.leg.cost_estimate==240
    link.leg.cost_estimate=None
    result=service._combine([quote],req,'outbound',surface_connectors=[link])[0]
    assert not result.price_complete and result.price_status=='fare_only' and not result.bookable


def test_wrong_city_or_wrong_offer_cannot_attach_a_ground_connector(repo):
    req=requirements();service=service_for(repo,req);quote=offer()
    link=connectors(req,service.settings,[quote])[0]
    link.requested_city='别的城市'
    assert not service._combine([quote],req,'outbound',surface_connectors=[link])
    link.requested_city='小城';link.offer_ids=['not-this-offer']
    assert not service._combine([quote],req,'outbound',surface_connectors=[link])


def test_last_arrival_includes_required_ground_egress_not_home_address(repo):
    req=requirements(latest_return='2026-11-08T21:00');service=service_for(repo,req)
    quote=offer('目的地','枢纽',8,depart=datetime(2026,11,8,18),arrive=datetime(2026,11,8,20))
    link=connectors(req,service.settings,[quote],'destination')[0]
    result=service._combine([quote],req,'return',surface_connectors=[link])[0]
    assert result.arrival_time==datetime(2026,11,8,21,40)
    assert not result.time_feasible and any(x['code']=='latest_return' for x in result.blocking)


def test_ground_access_respects_explicit_taxi_exclusion():
    req=requirements(additional_requirements='禁止打车')
    with pytest.raises(ToolError,match='排除'):
        connectors(req,Settings(_env_file=None),[offer()])


def test_changed_taxi_constraint_rejects_previously_cached_surface_candidate(repo):
    from app.tools.transport_service import transport_constraint_violations
    req=requirements();service=service_for(repo,req);quote=offer()
    links=connectors(req,service.settings,[quote])
    option=service._combine([quote],req,'outbound',surface_connectors=links)[0]
    req.notes='不要打车'
    assert any(code=='surface_access_excluded' for code,_ in transport_constraint_violations(option,req,None))


def test_another_owner_cannot_read_or_overwrite_candidate_archive(repo):
    from app.auth import actor_scope,Actor
    from app.errors import NotFoundError
    req=requirements();service=service_for(repo,req)
    with actor_scope(Actor(user_id='another-user')):
        with pytest.raises(NotFoundError):candidates_page(repo,service.runtime.trip_id)
        with pytest.raises(NotFoundError):
            repo.save_transport_candidates(service.runtime.trip_id,'outbound','wrong-run',req,[],[])


def test_ground_access_out_of_range_is_not_a_fake_route():
    req=requirements();settings=Settings(_env_file=None,transport_access_max_km=10)
    with pytest.raises(ToolError) as caught:connectors(req,settings,[offer()])
    assert caught.value.code=='surface_access_outside_search_range'


def test_refresh_access_keeps_original_requested_city_and_endpoint():
    req=requirements();settings=Settings(_env_file=None);quote=offer()
    access=SurfaceAccess(settings,client=GroundMap());link=connectors(req,settings,[quote])[0]
    fresh=quote.model_copy(update={'id':'new-quote'})
    refreshed=access.refresh(req,link,[fresh])[0]
    assert refreshed.requested_city==link.requested_city and refreshed.station==link.station
    assert refreshed.offer_ids==['new-quote'] and refreshed.evidence_id!=link.evidence_id


def test_all_65_candidates_are_accessible_beyond_the_recommendation_and_pool_caps(repo):
    req=requirements(max_transfers=0);service=service_for(repo,req)
    offers=[offer('小城',code=f'SYN{i:03}',price_per_person=i+50) for i in range(65)]
    service.provider=SimpleNamespace(mode='mcp',fixture=False,search=lambda direction,req:TransportQueryResult(offers=offers))
    plan,_=service.search(req,'outbound')
    assert len(plan.options)==3 and len(plan.candidates)<=40
    pages=[candidates_page(repo,service.runtime.trip_id,offset=i,limit=20) for i in (0,20,40,60)]
    assert all(p['total']==65 for p in pages)
    assert len({x['id'] for p in pages for x in p['items']})==65


def test_budget_filter_compares_round_trip_and_marks_missing_hotel_price(repo):
    req=requirements(budget_mode='known',budget=1200);service=service_for(repo,req)
    out=service._build_option([offer('小城')],req,'outbound')
    ret=service._build_option([offer('目的地','小城',8)],req,'return')
    for direction,option in [('outbound',out),('return',ret)]:
        repo.save_transport_candidates(service.runtime.trip_id,direction,'nationwide',req,[option],[])
    page=candidates_page(repo,service.runtime.trip_id)
    assert page['items'][0]['budget_assessment']['status']=='unknown'
    assert candidates_page(repo,service.runtime.trip_id,budget='within')['total']==0
    req.hotel.total_price=100
    for direction,option in [('outbound',out),('return',ret)]:
        repo.save_transport_candidates(service.runtime.trip_id,direction,'nationwide',req,[option],[])
    assert candidates_page(repo,service.runtime.trip_id,budget='within')['total']==1
    out.group_price=2000
    repo.save_transport_candidates(service.runtime.trip_id,'outbound','nationwide',req,[out],[])
    assert candidates_page(repo,service.runtime.trip_id)['total']==0
    assert candidates_page(repo,service.runtime.trip_id,budget='over')['total']==1


def test_candidate_api_uses_normal_trip_authorization_and_bounds(client):
    assert client.get('/api/trips/missing/transport-candidates').status_code==404
    assert client.get('/api/trips/missing/transport-candidates?limit=2000').status_code==422


def test_same_airport_is_not_automatically_a_45_minute_protected_connection(repo):
    req=requirements();service=service_for(repo,req)
    first=offer('小城','枢纽')
    second=offer('枢纽','目的地',depart=first.arrive+timedelta(minutes=90),arrive=first.arrive+timedelta(hours=4))
    result=service._build_option([first,second],req,'outbound')
    assert not result.time_feasible and not result.bookable


def test_one_sold_out_leg_blocks_connection_even_when_other_seats_are_unknown(repo):
    from app.tools.transport_service import can_plan_option
    req=requirements();service=service_for(repo,req)
    first=offer('小城','枢纽',mode='train',seats_available=None,availability_status='available')
    last=offer('枢纽','目的地',mode='train',depart=first.arrive+timedelta(hours=3),
               arrive=first.arrive+timedelta(hours=5),seats_available=0,availability_status='sold_out')
    option=service._build_option([first,last],req,'outbound')
    assert option.availability_status=='sold_out' and not can_plan_option(option,req)


def test_rejected_combinations_do_not_expand_model_evidence_or_candidate_pages(repo):
    req=requirements(max_transfers=0);service=service_for(repo,req)
    rows=[offer('小城',code=f'SOLD-{i}',seats_available=0,availability_status='sold_out') for i in range(80)]
    rows.append(offer('小城',code='AVAILABLE'))
    service.provider=SimpleNamespace(mode='synthetic',fixture=False,search=lambda direction,req:TransportQueryResult(offers=rows))
    plan,evidence=service.search(req,'outbound')
    assert plan.audit['rejected']==80 and len(plan.rejected)==3
    assert len([e for e in evidence if e.payload.get('option')])==1
    assert candidates_page(repo,service.runtime.trip_id)['total']==1


def test_pagination_reads_only_page_payloads_from_normalized_archive(repo,monkeypatch):
    from app.tools import candidate_catalog
    req=requirements();service=service_for(repo,req)
    options=[service._build_option([offer('小城',code=f'SYN-{i}')],req,'outbound') for i in range(65)]
    repo.save_transport_candidates(service.runtime.trip_id,'outbound','nationwide',req,options,[])
    assert repo.transport_candidates(service.runtime.trip_id,'outbound')['payload_json']=='[]'
    monkeypatch.setattr(candidate_catalog.TransportOption,'model_validate',lambda *args,**kwargs:
        (_ for _ in ()).throw(AssertionError('分页不能重新解析全部交通方案')))
    page=candidates_page(repo,service.runtime.trip_id,offset=40,limit=20)
    assert page['total']==65 and len(page['items'])==20 and page['items'][0]['segments'][0]['code']=='SYN-40'


def test_failed_search_keeps_its_coverage_and_does_not_leave_old_candidates(repo):
    req=requirements(max_transfers=0);service=service_for(repo,req)
    coverage=[{'from':req.origin_city,'to':req.destination_city,'status':'failed'}]
    service.provider=SimpleNamespace(mode='mcp',fixture=False,search=lambda direction,req:
        TransportQueryResult(status='failed',coverage=coverage,failures=[{'code':'mcp_timeout','message':'合成故障'}]))
    plan,_=service.search(req,'outbound')
    page=candidates_page(repo,service.runtime.trip_id)
    assert plan.coverage==coverage and page['coverage']==coverage and not page['items']


def test_airport_ground_transfer_quotes_count_cars_for_the_whole_group():
    from app.tools.adapters import create_transfer_route_tool
    client=GroundMap()
    route=create_transfer_route_tool(client,trip_id='synthetic',station='机场',station_city='枢纽',
        target=GeoPoint(name='酒店',lat=30,lon=120),target_city='目的地',group_size=5).invoke({})
    assert route['leg']['cost_estimate']==240


def test_refresh_business_terms_include_ground_time_and_group_cost(repo):
    from app.tools.transport_freshness import business_terms
    req=requirements();service=service_for(repo,req)
    option=service._build_option([offer('小城')],req,'outbound')
    changed=option.model_copy(deep=True)
    changed.door_to_door[0].cost+=30
    assert business_terms(changed)!=business_terms(option)


def test_slightly_higher_train_fare_can_win_after_real_station_access_cost(repo):
    from app.agents.transport import TransportAgent
    from app.domain.door_to_door import TransferPlan
    req=requirements();service=service_for(repo,req);service.amap=object()
    cheap=service._build_option([offer('小城',mode='train',from_station='远郊站',price_per_person=100)],req,'outbound')
    near=service._build_option([offer('小城',mode='train',from_station='小城站',price_per_person=180)],req,'outbound')
    back=service._build_option([offer('目的地','小城',8,mode='train')],req,'return')
    def refine(option,bound):
        cost=300 if option.segments[0].from_station=='远郊站' else 10
        key='home_to_station' if option.direction=='outbound' else 'hotel_to_station'
        result=service._build_option(option.segments,bound,option.direction,
            transfers={key:TransferPlan(minutes=30,cost=cost,verified=True)})
        result.id=option.id
        return result
    service.refine_doors=refine
    agent=TransportAgent(service.settings,service.runtime);agent.service=service
    selected,_=agent._refine_pair(req,cheap,back,[cheap,near],[back],lambda a,b:a.arrive_hotel<b.leave_hotel)
    assert selected.id==near.id and selected.group_price>cheap.group_price


def test_failed_connection_does_not_cycle_through_cabins_and_hide_valid_direct_train(repo):
    from app.agents.transport import TransportAgent
    req=requirements();service=service_for(repo,req);service.amap=object()
    bad=service._build_option([offer('小城',code='BAD')],req,'outbound')
    another=bad.model_copy(deep=True);another.id='another-cabin';another.segments[0].cabin='其他席别'
    good=service._build_option([offer('小城',code='DIRECT')],req,'outbound')
    back=service._build_option([offer('目的地','小城',8)],req,'return')
    calls=[]
    def refine(option,bound):
        calls.append(option.id)
        return option.model_copy(update={'time_feasible':False,'feasible':False}) if option.segments[0].code=='BAD' else option
    service.refine_doors=refine
    agent=TransportAgent(service.settings,service.runtime);agent.service=service
    selected,_=agent._refine_pair(req,bad,back,[bad,another,good],[back],lambda a,b:a.arrive_hotel<b.leave_hotel)
    assert selected.id==good.id and another.id not in calls


def test_same_station_candidate_gets_refined_before_many_cheap_cross_station_routes(repo):
    from app.agents.transport import TransportAgent
    req=requirements(max_transfers=1);service=service_for(repo,req)
    def connection(index,same=False):
        a=offer('小城','中转城',mode='train',code=f'K{index}',from_station='小城站',
                to_station='中转城站' if same else '中转郊县站')
        b=offer('中转城','目的地',mode='train',code='K99',from_station='中转城站',
                depart=datetime(2026,11,6,15),arrive=datetime(2026,11,6,17))
        result=service._build_option([a,b],req,'outbound')
        result.group_price=100+index
        return result
    cheap=[connection(i) for i in range(6)]
    same=connection(20,True)
    back=service._build_option([offer('目的地','小城',8,mode='train')],req,'return')
    calls=[]
    def refine(option,bound):
        calls.append(option.id)
        result=option.model_copy(deep=True)
        if option.direction=='outbound':
            result.door_to_door[0].cost=5 if option.id==same.id else 200
        return result
    service.refine_doors=refine
    agent=TransportAgent(service.settings,service.runtime);agent.service=service
    selected,_=agent._refine_pair(req,cheap[0],back,[*cheap,same],[back],lambda a,b:a.arrive_hotel<b.leave_hotel)
    assert same.id in calls and selected.id==same.id
    assert len(calls)<=8  # 保留既有的有限地图查询额度。


def test_city_without_airport_does_not_request_country_when_rail_identity_is_known(repo):
    from app.agents.transport import failure_presentation
    req=requirements();service=service_for(repo,req)
    rail=service._build_option([offer('小城',mode='train')],req,'outbound')
    failure={'mode':'flight','code':'aviation_location_not_found','message':'未查到该市航空地点'}
    bundle=TransportBundle(TransportPlan(direction='outbound',options=[rail],failures=[failure]),
        TransportPlan(direction='return',options=[]),failures=[failure,{'code':'transport_time_infeasible','message':'本次接驳比较未取得完整往返'}])
    assert failure_presentation(bundle)['type']!='clarification'


def test_finally_selected_pool_candidate_is_visible_in_recommendations(repo):
    from app.agents.transport import TransportAgent
    req=requirements();service=service_for(repo,req)
    a=service._build_option([offer('小城')],req,'outbound')
    b=a.model_copy(update={'id':'new-selected'})
    plan=TransportPlan(direction='outbound',options=[a],candidates=[a,b])
    TransportAgent._replace_option(plan,b)
    assert [o.id for o in plan.options]==[b.id]


@pytest.mark.parametrize('modern',[False,True])
def test_old_geocoding_results_cannot_bypass_new_station_search(repo,modern):
    from app.tools.transport_freshness import reuse_bundle
    req=requirements();service=service_for(repo,req);options={}
    for key,direction,left,right,day in [('outbound','outbound','小城','目的地',6),('inbound','return','目的地','小城',8)]:
        option=service._build_option([offer(left,right,day,quote_provider='synthetic',quote_price_basis='adult')],req,direction)
        if not modern:option.search_version=''
        ev=service._option_evidence(option,req,direction);ev.trip_id=service.runtime.trip_id
        repo.save_evidence([ev]);options[key]=option.model_dump(mode='json')
    result=reuse_bundle(service.settings,service.runtime,req,options,None,[])
    assert (result is not None)==modern


def test_suboperation_timeout_keeps_previously_completed_segments(monkeypatch):
    from tests.test_journey_search import setup
    req,settings,direct,provider=setup()
    original=direct.search
    def query(direction,req):
        if req.origin_city!='原点' or req.destination_city!='目的地':raise ToolError('tool_timeout','合成分段超时')
        return original(direction,req)
    monkeypatch.setattr(direct,'search',query)
    result=provider.search('outbound',req)
    assert result.offers and any(x['code']=='journey_leg_timeout' for x in result.failures)


def test_suboperation_keeps_parent_deadline_and_propagates_cancellation(monkeypatch):
    from app.tools import execution
    clock=[0];cancelled=[False]
    monkeypatch.setattr(execution,'monotonic',lambda:clock[0])
    with execution.execution_scope(30,lambda:cancelled[0]):
        with pytest.raises(ToolError) as caught:
            with execution.suboperation_scope(3):
                clock[0]=4
                execution.check_execution()
        assert caught.value.code=='tool_timeout'
        assert execution.remaining_timeout(30)==26
        cancelled[0]=True
        with pytest.raises(ToolError) as caught:
            with execution.suboperation_scope(3):pass
        assert caught.value.code=='tool_cancelled'
        cancelled[0]=False


def test_joint_selection_uses_actual_commute_instead_of_cheapest_hotel(repo):
    from app.tools.joint_planning import select_lodging
    req=requirements(local_transport_preference='public');service=service_for(repo,req)
    out=service._build_option([offer('小城')],req,'outbound')
    ret=service._build_option([offer('目的地','小城',8)],req,'return')
    bundle=TransportBundle(TransportPlan(direction='outbound',options=[out]),TransportPlan(direction='return',options=[ret]),out,ret)
    class CommuteMap(GroundMap):
        def transit_route(self,a,b,city,departure):
            far='偏远酒店' in (a.name,b.name)
            return RouteLeg(from_name=a.name,to_name=b.name,mode='transit',minutes=100 if far else 10,
                distance_km=30 if far else 2,cost_estimate=80 if far else 3,fact_type='tool_fact')
    service.amap=CommuteMap()
    service.refine_doors=lambda option,req:option
    now=now_local()
    def hotel(name,price,lat):
        return HotelQuote(quote_id=name,hotel_name=name,city=req.destination_city,check_in=req.start_date,check_out=req.end_date,
            rooms=1,travelers=req.travelers,spending_style=req.spending_style,room_type='合成房型',total_price=price,
            currency='CNY',price_complete=True,available=True,location=GeoPoint(name=name,lat=lat,lon=120),
            source_name='合成报价',retrieved_at=now,valid_until=now+timedelta(hours=1))
    quotes=[hotel('偏远酒店',100,30.2),hotel('活动区酒店',220,30.05)]
    pois=[{'location':{'name':'明确景点','lat':30,'lon':120}}]
    before=req.model_dump()
    result=select_lodging(req,bundle,quotes,service,pois)
    assert result[0].hotel_name=='活动区酒店'
    assert len(result[3])==2 and all(x['commute_complete'] for x in result[3])
    assert req.model_dump()==before


def test_joint_selection_does_not_replace_explicitly_fixed_hotel(repo):
    from app.tools.joint_planning import select_lodging
    req=requirements(notes='酒店不换',hotel={'name':'用户指定酒店'})
    service=service_for(repo,req)
    # 不匹配的报价在发出任何路径请求之前被排除。
    assert select_lodging(req,None,[SimpleNamespace(hotel_name='其他酒店')],service,[]) is None
