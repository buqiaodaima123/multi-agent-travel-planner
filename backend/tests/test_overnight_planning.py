from copy import deepcopy
from datetime import datetime
from unittest.mock import patch

from app.agents.planner import PlannerAgent
from app.agents.research import ResearchAgent
from app.domain.costing import accommodation_estimate
from app.domain.models import TripRequirements, TransportOffer, ItemType
from app.domain.rules import compute_playable_windows, build_budget, validate_itinerary
from app.tools.base import RunContext
from app.tools.transport_service import TransportService
from tests.helpers import BASE_START, FULL_REQ, d


def request():
    data = deepcopy(FULL_REQ)
    data.update(end_date=d(4), duration_days=5, latest_return=d(4) + 'T22:00',
        budget=5000, spending_style='economy', allowed_modes=['train'], hotel={'booked': False, 'price_per_night': 250})
    return TripRequirements.model_validate(data)


def train(direction, start, end):
    return TransportOffer(direction=direction, mode='train', code='Z1' if direction == 'outbound' else 'Z2',
        depart=datetime.fromisoformat(start), arrive=datetime.fromisoformat(end), price_per_person=243,
        seats_available=10, price_complete=True, from_city='哈尔滨' if direction == 'outbound' else '杭州',
        to_city='杭州' if direction == 'outbound' else '哈尔滨')


def runtime(service, req):
    view = service.create_trip(message='', requirements=req.model_dump(mode='json'))
    trip_id = view['trip']['id']
    service.repo.create_run('overnight-run', trip_id, 'offline_demo', 'v2')
    return RunContext(service.repo, trip_id, 'overnight-run', settings=service.settings)


def test_overnight_windows_stays_and_transport_days(service):
    req = request()
    rt = runtime(service, req)
    transport = TransportService(service.settings, rt)
    out = transport._build_option([train('outbound', d(0) + 'T10:00', d(1) + 'T09:00')],req,'outbound')
    ret = transport._build_option([train('return', d(3) + 'T18:00', d(4) + 'T20:00')],req,'return')
    assert out.feasible and ret.feasible
    windows = compute_playable_windows(req,out,ret)
    assert windows[0][0] == windows[0][1]
    assert windows[1][0] >= out.arrive_hotel
    assert windows[3][1] <= ret.leave_hotel
    assert windows[4][0] == windows[4][1]
    lodging = accommodation_estimate(req,out,ret)
    assert lodging['amount'] == 500
    research = ResearchAgent(service.settings,service.store,None).run(req,rt)
    result = PlannerAgent(service.settings,None).plan(req=req,research=research,outbound=out,inbound=ret,
        windows=windows,base_days=None,scope_day_indexes=[],instruction='',runtime=rt)
    for index in (0,4):
        assert not any(item.type in {ItemType.SIGHT,ItemType.MEAL} for item in result.days[index].items)
        assert any(item.type == ItemType.TRANSPORT for item in result.days[index].items)
    assert any(item.type == ItemType.HOTEL for item in result.days[1].items)
    budget = build_budget(req,result.days,out,ret)
    assert budget.accommodation == 500
    assert '在途餐饮' in budget.estimated_categories
    assert all(item.start.date() == day.date for day in result.days for item in day.items)


def test_return_search_checks_previous_departure_dates(service):
    req = request()
    rt = runtime(service,req)
    calls = []
    class Provider:
        fixture = False
        mode = 'synthetic'
        def search(self,direction,bound):
            calls.append(bound.end_date.isoformat())
            if bound.end_date.isoformat() == d(3):
                return [train('return', d(3) + 'T18:00', d(4) + 'T20:00')]
            return [train('return', d(4) + 'T18:00', d(5) + 'T20:00')]
    transport = TransportService(service.settings,rt)
    transport.provider = Provider()
    plan, evidence = transport.search(req,'return')
    assert calls == [d(4), d(3), d(2)]
    assert plan.recommended.segments[0].depart.date().isoformat() == d(3)
    assert plan.recommended.arrive_home <= req.latest_return


def test_fixed_hotel_is_not_silently_discounted(service):
    req = request()
    rt = runtime(service,req)
    transport = TransportService(service.settings,rt)
    offer = train('outbound', d(0) + 'T10:00', d(1) + 'T09:00')
    req.hotel.booked = True
    req.hotel.total_price = 1800
    option = transport._build_option([offer],req,'outbound')
    assert not option.feasible
    assert accommodation_estimate(req,option,None)['amount'] == 1800


def test_full_workflow_can_plan_overnight_roundtrip(service, monkeypatch):
    req = request()
    original = TransportService.__init__
    class Provider:
        fixture = False
        mode = 'synthetic'
        def search(self,direction,bound):
            if direction == 'outbound':
                return [train(direction, d(0) + 'T10:00', d(1) + 'T09:00')]
            if bound.end_date.isoformat() == d(3):
                return [train(direction, d(3) + 'T18:00', d(4) + 'T20:00')]
            return [train(direction, d(4) + 'T18:00', d(5) + 'T20:00')]
    def init(self,*args,**kwargs):
        original(self,*args,**kwargs)
        self.provider = Provider()
    monkeypatch.setattr(TransportService,'__init__',init)
    created = service.create_trip(message='', requirements=req.model_dump(mode='json'))
    view = service.execute_conditions(created['trip']['id'])
    assert view['pending_action']['type'] == 'plan_confirmation', view['pending_action']
    assert view['draft']['budget']['accommodation'] == 500
    assert len(view['draft']['days']) == 5
    assert view['draft']['budget']['total'] <= 5000
