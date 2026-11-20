from datetime import timedelta

from app.agents.planner import PlannerAgent
from app.domain.issues import repair_target
from app.domain.models import DayPlan, Evidence, GeoPoint, RouteLeg
from app.domain.rules import build_budget, validate_itinerary
from app.errors import ToolError
from app.tools.transport_service import TransportService
from tests.test_transport_semantics import AT, offer, requirements, runtime


class Map:
    def __init__(self, fail=False):
        self.fail = fail

    def geocode(self, name, city):
        if self.fail:
            raise ToolError('amap_no_result', '合成失败')
        return GeoPoint(name=name, lat=30, lon=120)

    def driving_route(self, origin, end):
        return RouteLeg(from_name=origin.name, to_name=end.name, minutes=45, distance_km=35, cost_estimate=80)


def test_intercity_failure_keeps_error_and_routes_to_transport(repo):
    req = requirements()
    rt = runtime(repo, req)
    service = TransportService(rt.settings, rt, Map(fail=True))
    leg = offer('return', 'G2', AT, AT + timedelta(hours=2), 200)
    leg.to_city, leg.to_station = '长春', '长春站'
    option = service.refine_doors(service._build_option([leg], req, 'return'), req)
    assert option.arrive_home is None
    gap = next(x for x in option.verification_pending if x['code'] == 'intercity_home_transfer_unverified')
    assert gap['severity'] == 'error' and gap['failure_reason']
    option.evidence_id = 'ev_return'
    ev = Evidence(id=option.evidence_id, kind='transport', payload={'option': option.model_dump(mode='json')})
    items = PlannerAgent(rt.settings, None)._system_items(req, option, option, (AT, AT), 0, AT.date())
    days = [DayPlan(date=AT.date(), day_index=0, items=items, window_start=AT, window_end=AT)]
    issues = validate_itinerary(req, days, build_budget(req, days, None, option), [ev], windows={0:(AT, AT)})
    issue = next(x for x in issues if x.code == 'intercity_transfer_unverified')
    assert repair_target([issue]) == 'transport'


def test_station_route_time_and_cost_or_explicit_budget_gap(repo):
    req = requirements(max_transfers=1)
    rt = runtime(repo, req)
    first = offer('return', 'G1', AT, AT + timedelta(hours=1), 200)
    second = offer('return', 'F2', AT + timedelta(hours=5), AT + timedelta(hours=7), 200)
    first.to_city = second.from_city = '上海'
    first.to_station, second.from_station = '虹桥站', '虹桥机场'
    for fail in (False, True):
        service = TransportService(rt.settings, rt, Map(fail=fail))
        option = service.refine_doors(service._build_option([first, second], req, 'return'), req)
        items = PlannerAgent(rt.settings, None)._system_items(req, option, option, (AT, AT), 0, AT.date())
        connections = [x for x in items if '换乘：' in x.title]
        assert connections
        day = DayPlan(date=AT.date(), day_index=0, items=items, window_start=AT, window_end=AT)
        budget = build_budget(req, [day], None, option)
        if fail:
            assert any('换乘' in x and '未计入' in x for x in budget.incomplete_reasons)
        else:
            assert connections[0].cost == 80
            assert connections[0].evidence_ids
            evidence = repo.get_evidence(connections[0].evidence_ids[0])
            assert evidence.payload['leg']['minutes'] == 45
            assert (connections[0].end - connections[0].start).total_seconds() == 45 * 60
