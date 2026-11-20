"""用合成全国目录和分段供应商验证通用路线查询，不访问实网。"""
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from app.config import Settings
from app.domain.models import TransportOffer, TransportQueryResult, TripRequirements
from app.errors import ToolError
from app.tools.journey_search import JourneySearchProvider
from app.tools.transport_service import TransportService


class Catalog:
    def resolve_city(self,name):return SimpleNamespace(name=name,id=name,public=lambda:{'name':name})
    def hubs(self,a,b,limit=3,allowed=None):
        return [SimpleNamespace(id=name,query_name=name,public=lambda name=name:{'name':name}) for name in (allowed or ['中转甲','中转乙'])][:limit]


@pytest.mark.parametrize('failure_at',[1,2])
def test_supplier_balance_error_stops_remaining_hub_queries_and_retains_prior_quotes(failure_at):
    req=TripRequirements(origin_city='甲城',destination_city='乙城',start_date='2026-11-06',end_date='2026-11-08',max_transfers=1)
    direct=Direct();original=direct.search
    def query(direction,bound):
        if len(direct.calls)+1==failure_at:
            direct.calls.append(('balance',))
            return TransportQueryResult(status='failed',failures=[{'code':'mcp_supplier_insufficient_balance','message':'余额不足'}])
        return original(direction,bound)
    direct.search=query
    provider=JourneySearchProvider(Settings(_env_file=None),direct,catalog=Catalog(),surface=None)
    result=provider.search('outbound',req)
    assert len(direct.calls)==failure_at
    assert any(f['code']=='mcp_supplier_insufficient_balance' for f in result.failures)
    assert bool(result.offers)==(failure_at==2)


class Direct:
    def __init__(self,*,no_air=None,overnight=False):
        self.calls=[];self.no_air=set(no_air or []);self.overnight=overnight
    def search(self,direction,req):
        a,b=(req.origin_city,req.destination_city) if direction=='outbound' else (req.destination_city,req.origin_city)
        day=req.start_date if direction=='outbound' else req.end_date
        self.calls.append((a,b,day,tuple(req.allowed_modes)))
        result=TransportQueryResult()
        for mode in req.allowed_modes:
            if mode=='flight' and (a in self.no_air or b in self.no_air):
                result.failures.append({'mode':'flight','code':'aviation_location_not_found','message':'合成无航空地点'})
                continue
            hour=7 if a in {'原点','目的地'} else 13 if a=='中转甲' else 18
            depart=datetime.combine(day,datetime.min.time())+timedelta(hours=hour)
            arrive=depart+timedelta(hours=2)
            if self.overnight and a=='原点' and b.startswith('中转'):
                arrive=depart.replace(hour=23)+timedelta(hours=10)
            result.offers.append(TransportOffer(direction=direction,mode=mode,code=f'{a}-{b}-{mode}',
                from_city=a,to_city=b,from_station=a+mode,to_station=b+mode,depart=depart,arrive=arrive,
                price_per_person=100,currency='CNY',price_complete=True,seats_available=9))
        result.status='partial' if result.failures and result.offers else 'failed' if result.failures else 'ok'
        return result


def setup(**overrides):
    req=TripRequirements(origin_city='原点',destination_city='目的地',start_date='2026-11-06',end_date='2026-11-08',
                         earliest_departure='2026-11-06T07:00',latest_return='2026-11-08T23:00')
    settings=Settings(_env_file=None,transport_search_hubs=2,**overrides)
    direct=Direct()
    provider=JourneySearchProvider(settings,direct,catalog=Catalog())
    return req,settings,direct,provider


def test_all_five_types_are_built_from_actual_queried_segments():
    req,settings,direct,provider=setup()
    before=req.model_dump()
    result=provider.search('outbound',req)
    service=TransportService(settings,None)
    options=service._combine(result.offers,req,'outbound')
    assert {'flight_direct','train_direct','flight_transfer','train_transfer','air_rail'} <= {o.route_type for o in options}
    assert any(len(o.segments)==3 for o in options)
    assert all(s in result.offers for o in options for s in o.segments)
    assert req.model_dump()==before


def test_city_without_airport_can_connect_by_rail_to_flight():
    req,settings,direct,provider=setup();direct.no_air={'原点'}
    data=provider.search('outbound',req)
    options=TransportService(settings,None)._combine(data.offers,req,'outbound')
    mixed=[o for o in options if o.route_type=='air_rail']
    assert mixed and all(o.segments[0].mode=='train' for o in mixed)
    assert data.status=='partial' and any(o.route_type=='train_direct' for o in options)


def test_explicit_direct_only_does_not_query_hubs():
    req,settings,direct,provider=setup();req.max_transfers=0
    data=provider.search('outbound',req)
    assert len(direct.calls)==1
    assert all(x['status']=='excluded_by_conditions' for x in data.coverage if x.get('kind') in {'flight_transfer','train_transfer','air_rail'})


def test_required_leg_uses_transport_budget_instead_of_generic_timeout(monkeypatch):
    from app.tools import execution
    req, settings, direct, provider = setup()
    req.max_transfers = 0
    clock = [0.0]
    monkeypatch.setattr(execution, 'monotonic', lambda:clock[0])
    original = direct.search
    def slow(direction, bound):
        clock[0] += 16  # 普通工具15秒，交通45秒；真实完成时间尚未超交通预算。
        return original(direction, bound)
    monkeypatch.setattr(direct, 'search', slow)
    with execution.execution_scope(45, lambda:False):
        result = provider.search('outbound', req)
        assert result.offers and not result.failures
        assert execution.remaining_timeout(45) == 29


def test_transport_total_deadline_still_rejects_late_required_leg(monkeypatch):
    from app.tools import execution
    req, settings, direct, provider = setup()
    req.max_transfers = 0
    clock = [0.0]
    monkeypatch.setattr(execution, 'monotonic', lambda:clock[0])
    original = direct.search
    def late(direction, bound):
        clock[0] += 46
        return original(direction, bound)
    monkeypatch.setattr(direct, 'search', late)
    with pytest.raises(ToolError) as caught:
        with execution.execution_scope(45, lambda:False):
            provider.search('outbound', req)
    assert caught.value.code == 'tool_timeout'


def test_optional_hub_leg_has_its_own_cap_and_keeps_direct_result(monkeypatch):
    from app.tools import execution
    req, settings, direct, provider = setup()
    settings.transport_leg_timeout_seconds = 3
    clock = [0.0]
    monkeypatch.setattr(execution, 'monotonic', lambda:clock[0])
    original = direct.search
    def slow_hub(direction, bound):
        if bound.origin_city != '原点' or bound.destination_city != '目的地':
            clock[0] += 4
        return original(direction, bound)
    monkeypatch.setattr(direct, 'search', slow_hub)
    with execution.execution_scope(45, lambda:False):
        result = provider.search('outbound', req)
        assert result.offers and any(x['code']=='journey_leg_timeout' for x in result.failures)


def test_overnight_connections_query_the_actual_next_day():
    req,settings,direct,provider=setup();direct.overnight=True
    data=provider.search('outbound',req)
    assert any(a=='中转甲' and str(day)=='2026-11-07' for a,b,day,m in direct.calls)
    assert any(len(o.segments)>1 and o.segments[0].arrive.date()==o.segments[1].depart.date()
               for o in TransportService(settings,None)._combine(data.offers,req,'outbound'))


def test_return_direction_is_bound_without_reversing_dates_or_user_request():
    req,settings,direct,provider=setup();before=req.model_dump()
    data=provider.search('return',req)
    assert direct.calls[0][:3]==('目的地','原点',req.end_date)
    assert all(o.direction=='return' for o in data.offers)
    assert req.model_dump()==before


def test_metadata_failure_keeps_successful_direct_quotes_and_reports_coverage():
    req,settings,direct,provider=setup()
    class Unavailable(Catalog):
        def resolve_city(self,name):raise ToolError('catalog_unavailable','失败')
    provider.catalog=Unavailable()
    result=provider.search('outbound',req)
    assert result.offers and result.warnings
    assert any(x.get('kind')=='location_catalog' and x['status']=='unavailable' for x in result.coverage)


def test_search_budget_stops_before_new_calls_and_keeps_completed_results(monkeypatch):
    from app.tools import journey_search
    req,settings,direct,provider=setup()
    monkeypatch.setattr(journey_search,'remaining_timeout',lambda seconds:5)
    result=provider.search('outbound',req)
    assert len(direct.calls)==1 and result.offers
    assert any(x.get('status')=='not_searched' for x in result.coverage)


def test_refresh_queries_selected_legs_and_their_actual_dates_only():
    req,settings,direct,provider=setup();req.max_transfers=0
    selected=provider.search('outbound',req).offers[:1]
    direct.calls.clear()
    data=provider.refresh('outbound',req,selected)
    assert len(direct.calls)==1 and direct.calls[0][2]==selected[0].depart.date()
    assert direct.calls[0][3]==(selected[0].mode,) and data.offers


def test_explicit_transfer_limit_is_enforced_for_three_leg_candidates():
    req,settings,direct,provider=setup();req.max_transfers=1
    result=provider.search('outbound',req)
    options=TransportService(settings,None)._combine(result.offers,req,'outbound')
    assert all(o.transfers<=1 for o in options)
