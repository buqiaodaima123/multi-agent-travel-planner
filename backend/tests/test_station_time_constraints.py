"""班次时间边界：家庭接驳可选，中转衔接继续核验。全部使用合成班次。"""
from datetime import datetime, timedelta
import pytest
from app.config import Settings
from app.domain.models import PurchasedTicket
from app.domain.door_to_door import TransferPlan
from app.tools.transport_service import TransportService
from tests.test_transport_semantics import requirements, offer, AT

@pytest.mark.parametrize('mode', ['train', 'flight'])
def test_first_departure_boundary_ignores_home_access(mode):
    req = requirements(earliest_departure='2026-11-06T07:00')
    svc = TransportService(Settings(_env_file=None), None)
    leg = offer('outbound', 'A1', AT.replace(hour=7), AT.replace(hour=10), 100, mode=mode)
    result = svc._build_option([leg], req, 'outbound', transfers={'home_to_station': TransferPlan(minutes=180, verified=True)})
    assert result.time_feasible and result.leave_home < req.earliest_departure
    assert result.departure_time == req.earliest_departure
    early = leg.model_copy(update={'depart':leg.depart-timedelta(seconds=1)})
    assert any(x['code']=='earliest_departure' for x in svc._build_option([early], req, 'outbound').blocking)

@pytest.mark.parametrize('mode', ['train', 'flight'])
def test_final_arrival_boundary_ignores_home_access_and_midnight(mode):
    req = requirements(latest_return='2026-11-06T23:00')
    svc = TransportService(Settings(_env_file=None), None)
    leg = offer('return', 'R1', AT.replace(hour=20), AT.replace(hour=23), 100, mode=mode)
    result = svc._build_option([leg], req, 'return', transfers={'station_to_home':TransferPlan(minutes=180,verified=True)})
    assert result.time_feasible and result.arrive_home.date() > req.end_date
    assert result.arrival_time == req.latest_return
    late = leg.model_copy(update={'arrive':leg.arrive+timedelta(seconds=1)})
    assert any(x['code']=='latest_return' for x in svc._build_option([late],req,'return').blocking)

@pytest.mark.parametrize('direction', ['outbound','return'])
@pytest.mark.parametrize('modes', [('train','train'),('flight','flight'),('train','flight'),('flight','train')])
def test_multileg_checks_first_departure_last_arrival_and_connection(direction, modes):
    req = requirements(max_transfers=1,earliest_departure='2026-11-06T07:00',latest_return='2026-11-06T22:00')
    svc = TransportService(Settings(_env_file=None), None)
    first = offer(direction,'G1',AT.replace(hour=7),AT.replace(hour=10),100,mode=modes[0]).model_copy(update={'to_city':'中转城','to_station':'中转站'})
    second = offer(direction,'G2',AT.replace(hour=13),AT.replace(hour=22),100,mode=modes[1]).model_copy(update={'from_city':'中转城','from_station':'中转站'})
    result = svc._build_option([first,second],req,direction)
    assert result.time_feasible
    assert result.intercity_minutes == 15*60
    assert result.model_dump(mode='json')['arrival_time']=='2026-11-06T22:00:00'
    short = second.model_copy(update={'depart':first.arrive+timedelta(minutes=1)})
    assert not svc._build_option([first,short],req,direction).time_feasible

@pytest.mark.parametrize('direction', ['outbound','return'])
def test_purchased_tickets_use_station_times(direction):
    req = requirements(earliest_departure='2026-11-06T07:00',latest_return='2026-11-06T23:00')
    svc = TransportService(Settings(_env_file=None), None)
    ticket = PurchasedTicket(direction=direction,mode='train',depart=AT.replace(hour=7 if direction=='outbound' else 20),arrive=AT.replace(hour=10 if direction=='outbound' else 23))
    result = svc._purchased_option(req,ticket,direction)
    assert result.time_feasible
    violation = ticket.model_copy(update={'depart':ticket.depart-timedelta(seconds=1)}) if direction=='outbound' else ticket.model_copy(update={'arrive':ticket.arrive+timedelta(seconds=1)})
    assert not svc._purchased_option(req,violation,direction).time_feasible
