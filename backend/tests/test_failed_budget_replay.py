"""固定实网暴露的2592元反例；报价与地图均为合成数据，不向用户提供这些测试报价。"""
from copy import deepcopy
from datetime import datetime, timedelta
from types import SimpleNamespace
import pytest

from app.agents.budget_repair import BudgetRepair
from app.agents.planner import PlannerAgent
from app.agents.react import ReactAction
from app.domain.door_to_door import TransferPlan
from app.domain.models import (DayPlan, Evidence, GeoPoint, HotelQuote, ItineraryItem,
                               RouteLeg, TransportOffer, TransportQueryResult, Trip, TripRequirements, now_local)
from app.domain.rules import build_budget, compute_playable_windows
from app.tools.base import RunContext
from app.tools.transport_service import TransportService
from tests.test_budget_react import Model, action


@pytest.mark.parametrize('arrival_minutes,expected_total',[(31,2475),(50,None)])
def test_failed_2592_yuan_plan_reaches_2475_without_relaxing_user_conditions(settings, repo,arrival_minutes,expected_total):
    hotel=GeoPoint(name='合成酒店',lat=39.86,lon=116.37)
    req=TripRequirements(origin_city='吉林市',destination_city='北京',start_date='2026-11-06',end_date='2026-11-10',
        earliest_departure='2026-11-06T07:00',latest_return='2026-11-10T22:00',travelers={'adults':1},
        budget=2500,budget_mode='known',pace='intensive',max_transfers=1,allowed_modes=['train'],
        hotel={'booked':False,'name':hotel.name,'location':hotel})
    trip=repo.create_trip(Trip(requirements=req));repo.create_run('replay',trip.id,'offline_demo','v2')
    runtime=RunContext(repo,trip.id,'replay',settings=settings);svc=TransportService(settings,runtime)
    def train(code,left,right,from_station,to_station,depart,arrive,price,direction='outbound'):
        return TransportOffer(mode='train',code=code,from_city=left,to_city=right,from_station=from_station,
            to_station=to_station,depart=depart,arrive=arrive,price_per_person=price,price_complete=True,
            quote_price_basis='adult',seats_available=10,availability_status='available',direction=direction,
            fact_type='fixture',source_name='合成报价')
    first=train('K336','吉林市','长春','吉林','九台','2026-11-06T07:42','2026-11-06T08:41',12.5)
    last=train('K340','长春','北京','长春','北京','2026-11-06T20:49','2026-11-07T09:40',128.5)
    back=train('G3533','北京','吉林市','北京朝阳','吉林','2026-11-10T07:49','2026-11-10T13:52',475,'return')
    route_evidence=Evidence(kind='route',source_name='合成接驳',fact_type='fixture')
    def transfer(minutes,cost):
        return TransferPlan(minutes=minutes,cost=cost,verified=True,evidence_id=route_evidence.id)
    outbound=svc._build_option([first,last],req,'outbound',transfers={
        'home_to_station':transfer(12,10),'station_to_hotel':transfer(31,41),'connection_1':transfer(79,124)})
    inbound=svc._build_option([back],req,'return',transfers={
        'hotel_to_station':transfer(42,75),'station_to_home':transfer(12,8)})
    evidence=[route_evidence,svc._option_evidence(outbound,req,'outbound'),svc._option_evidence(inbound,req,'return')]
    quote=HotelQuote(quote_id='fixture-hotel',hotel_name=hotel.name,city='北京',check_in='2026-11-07',check_out='2026-11-10',
        rooms=1,travelers=req.travelers,spending_style=req.spending_style,room_type='合成标准间',total_price=471,
        currency='CNY',available=True,price_complete=True,location=hotel,source_name='合成酒店报价',
        retrieved_at=now_local(),valid_until=now_local()+timedelta(minutes=20))
    quote_evidence=Evidence(kind='hotel_quote',source_name=quote.source_name,fact_type='fixture',
        retrieved_at=quote.retrieved_at,valid_until=quote.valid_until,payload={'quote':quote.model_dump(mode='json')})
    evidence.append(quote_evidence)
    windows=compute_playable_windows(req,outbound,inbound);days=[];planner=PlannerAgent(settings,None)
    for index in range(5):
        date=req.start_date+timedelta(days=index);window=windows[index]
        items=planner._system_items(req,outbound,inbound,window,index,date)
        for item in items:
            if item.type=='hotel':item.hotel_quote=quote;item.evidence_ids=[quote_evidence.id]
        if 1<=index<=3:
            for hour in (12,18):
                start=datetime.combine(date,datetime.min.time())+timedelta(hours=hour)
                meal_name=f'合成餐饮{index}-{hour}'
                items.append(ItineraryItem(type='meal',title=meal_name,start=start,end=start+timedelta(minutes=30),
                    cost=75,location=hotel.model_copy(update={'name':meal_name}),fact_type='fixture'))
            for hour in ((11,14,16) if index==1 else (9,14) if index==2 else (9,14)):
                start=datetime.combine(date,datetime.min.time())+timedelta(hours=hour)
                poi=Evidence(kind='poi',title=f'合成景点{index}-{hour}',source_name='合成景点资料',fact_type='fixture',
                             payload={'open_time':'08:00','close_time':'21:00','reservation':'not_required','ticket_price':60})
                evidence.append(poi)
                items.append(ItineraryItem(type='sight',title=poi.title,start=start,end=start+timedelta(minutes=40),
                    cost=60,cost_note='合成已核验门票',location=hotel.model_copy(update={'name':poi.title}),fact_type='fixture',evidence_ids=[poi.id]))
            start=datetime.combine(date,datetime.min.time())+timedelta(hours=19)
            items.append(ItineraryItem(type='transfer',title='合成市内路线',start=start,end=start+timedelta(minutes=10),
                cost=27 if index==3 else 25,fact_type='fixture',system=True,route_key=f'fixture-{index}',location=hotel))
        days.append(DayPlan(date=date,day_index=index,window_start=window[0],window_end=window[1],items=sorted(items,key=lambda i:i.start)))
    for ev in evidence:ev.trip_id=trip.id
    repo.save_evidence(evidence)
    budget=build_budget(req,days,outbound,inbound)
    assert budget.total==2592 and budget.local_transport==335 and budget.accommodation==471
    state={'trip_id':trip.id,'run_id':'replay','requirements':req.model_dump(mode='json'),
        'days':[d.model_dump(mode='json') for d in days],'outbound':outbound.model_dump(mode='json'),
        'inbound':inbound.model_dump(mode='json'),'evidence':[e.model_dump(mode='json') for e in evidence],
        'routes':{},'scope':[]}
    class Map:
        def geocode(self,name,city):return GeoPoint(name=name,lat=39.9,lon=116.4)
        def driving_route(self,a,b):
            return RouteLeg(from_name=a.name,to_name=b.name,mode='taxi',minutes=arrival_minutes if b.name==hotel.name else 12,
                cost_estimate=41 if b.name==hotel.name else 10,fact_type='fixture')
    engine=BudgetRepair(settings,runtime,req,state,Map())
    same=first.model_copy(update={'id':'same-station','to_station':'长春','arrive':datetime(2026,11,6,9,19),'price_per_person':19.5})
    # 多个更便宜的异站/席别变体不能挤掉略贵、但省掉124元接驳的同站组合。
    variants=[first.model_copy(update={'id':f'cheap-{i}','cabin':str(i)}) for i in range(8)]
    engine.service.provider=SimpleNamespace(mode='synthetic',fixture=False,search=lambda direction,bound:
        TransportQueryResult(offers=[*variants,same,last] if direction=='outbound' else [back]))
    before=deepcopy(state);model=Model([action('budget_compare_transport'),action('budget_evaluate'),
                                      ReactAction(action='finish',status='completed')])
    result=engine.run(model)
    assert state==before and repo.require_trip(trip.id).accepted_version_id is None
    if expected_total is None:
        assert 'budget' not in result
        failures=model.payloads[-1]['action_log'][1]['observation']['data']['failures']
        assert any(f['code']=='budget_transport_window_shortened' for f in failures)
        return
    assert 'budget' in result, model.payloads[-1]['action_log']
    assert result['budget']['total']==expected_total and result['budget']['total']<=req.budget
    assert result['budget_react']['status']=='completed' and engine.route_queries<=4
    assert result['outbound']['segments'][0]['to_station']=='长春'
    assert req.budget==2500 and req.earliest_departure.hour==7 and req.latest_return.hour==22
    assert state==before and repo.require_trip(trip.id).accepted_version_id is None
