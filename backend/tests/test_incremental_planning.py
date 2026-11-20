from threading import Event
from unittest.mock import patch

from app.agents.planner import PlannerAgent
from app.agents.research import ResearchAgent
from app.tools.transport_service import FixtureTransportProvider
from tests.helpers import create_trip


def draft(service):
    trip_id = create_trip(service)['trip']['id']
    service.execute_conditions(trip_id)
    return trip_id


def test_budget_reuses_queries_and_recalculates(service):
    trip_id = draft(service)
    with patch.object(ResearchAgent, '_collect_weather', side_effect=AssertionError('weather repeated')), patch.object(ResearchAgent, '_collect_pois', side_effect=AssertionError('poi repeated')), patch.object(FixtureTransportProvider, 'search', side_effect=AssertionError('paid query repeated')):
        service.update_requirements(trip_id, {'budget': 8000})
        view = service.execute_conditions(trip_id)
    assert view['draft']['budget']['limit'] == 8000
    assert view['condition_updates']['count'] == 0


def test_party_change_keeps_weather_and_reprices_transport(service):
    trip_id = draft(service)
    original = FixtureTransportProvider.search
    calls = []
    def search(self, direction, req):
        calls.append(direction)
        return original(self, direction, req)
    with patch.object(ResearchAgent, '_collect_weather', side_effect=AssertionError('weather repeated')), patch.object(FixtureTransportProvider, 'search', search):
        service.update_requirements(trip_id, {'travelers': {'adults': 1}})
        view = service.execute_conditions(trip_id)
    assert calls == ['outbound', 'return']
    assert view['requirements']['travelers']['adults'] == 1
    assert view['draft'] is not None


def test_expired_weather_only_refreshes_weather(service):
    trip_id = draft(service)
    with service.repo.db.connect() as conn:
        conn.execute("UPDATE planning_cache SET expires_at=0 WHERE trip_id=? AND cache_key LIKE 'research-weather:%'", (trip_id,))
    original = ResearchAgent._collect_weather
    calls = []
    def weather(self, *args):
        calls.append(True)
        return original(self, *args)
    with patch.object(ResearchAgent, '_collect_weather', weather), patch.object(ResearchAgent, '_collect_pois', side_effect=AssertionError('poi repeated')):
        service.update_requirements(trip_id, {'budget': 8000})
        service.execute_conditions(trip_id)
    assert len(calls) == 1


def test_planning_accepts_next_batch_without_restarting(service):
    trip_id = create_trip(service)['trip']['id']
    started, release = Event(), Event()
    original = PlannerAgent.plan
    calls = []
    def slow(self, **kwargs):
        calls.append(kwargs['req'].budget)
        started.set()
        assert release.wait(10)
        return original(self, **kwargs)
    with patch.object(PlannerAgent, 'plan', slow):
        first = service.begin_plan(trip_id)
        assert first['execution']['running']
        assert started.wait(5)
        try:
            updated = service.send_message(trip_id, '预算8000')
            assert updated['execution']['running']
            assert updated['requirements']['budget'] == 8000
            assert updated['condition_updates']['count'] > 0
            assert service.begin_plan(trip_id)['execution']['running']
            assert calls == [6500]
        finally:
            release.set()
        service._jobs[trip_id]['future'].result(10)
    view = service.view(trip_id)
    assert not view['execution']['running']
    assert view['draft']['budget']['limit'] == 6500
    assert view['requirements']['budget'] == 8000
    assert view['condition_updates']['plan_requirements']['budget'] == 6500
    assert view['condition_updates']['count'] > 0
    applied = service.execute_conditions(trip_id)
    assert applied['draft']['budget']['limit'] == 8000
    assert applied['condition_updates']['count'] == 0


def test_queued_day_edit_survives_completion(service):
    trip_id = create_trip(service)['trip']['id']
    started, release = Event(), Event()
    original = PlannerAgent.plan
    def slow(self, **kwargs):
        started.set()
        assert release.wait(10)
        return original(self, **kwargs)
    with patch.object(PlannerAgent, 'plan', slow):
        service.begin_plan(trip_id)
        assert started.wait(5)
        try:
            with patch.object(service, '_coordinator_merge', side_effect=AssertionError('unnecessary model')):
                view = service.send_message(trip_id, '第二天改成室内活动')
            assert view['condition_updates']['instructions'][0]['scope'] == [1]
        finally:
            release.set()
        service._jobs[trip_id]['future'].result(10)
    view = service.view(trip_id)
    assert view['condition_updates']['instructions'][0]['scope'] == [1]
    updated = service.execute_conditions(trip_id)
    assert updated['draft']['revision_scope'] == [1]


def test_snapshot_planning_does_not_resend_conversation(service, monkeypatch):
    from tests.test_context_request import builder, build
    from app.tools.base import RunContext
    trip_id = create_trip(service)['trip']['id']
    service.repo.create_run('snapshot-context', trip_id, 'offline_demo', 'v2')
    runtime = RunContext(service.repo, trip_id, 'snapshot-context', settings=service.settings)
    runtime.snapshot_planning = True
    def forbidden(*args, **kwargs):
        raise AssertionError('full conversation selected')
    monkeypatch.setattr('app.context.summary.HistoryContext.select', forbidden)
    prepared = build(builder('planner', runtime=runtime), {'requirements': service.view(trip_id)['requirements'],
        'scope_day_indexes': [1], 'instruction': '第二天少走一点'})
    assert '_history_context' not in prepared.payload
    assert prepared.stats['history_policy'] == 'structured_snapshot'


def test_date_change_invalidates_dated_queries(service):
    trip_id = draft(service)
    calls = []
    original = ResearchAgent._collect_weather
    def weather(self, *args):
        calls.append(args[0].start_date.isoformat())
        return original(self, *args)
    with patch.object(ResearchAgent, '_collect_weather', weather):
        service.update_requirements(trip_id, {'start_date': '2026-11-13', 'end_date': '2026-11-15',
            'earliest_departure': '2026-11-13T06:30', 'latest_return': '2026-11-15T22:00'})
        service.execute_conditions(trip_id)
    assert calls == ['2026-11-13']


def test_withdrawn_cached_evidence_is_queried_again(service):
    trip_id = draft(service)
    evidence = next(item for item in service.repo.list_evidence(trip_id) if item.kind == 'poi')
    evidence.payload['source_unavailable'] = True
    service.repo.save_evidence([evidence])
    original = ResearchAgent._collect_pois
    calls = []
    def pois(self, *args):
        calls.append(True)
        return original(self, *args)
    with patch.object(ResearchAgent, '_collect_pois', pois):
        service.update_requirements(trip_id, {'budget': 8000})
        service.execute_conditions(trip_id)
    assert calls == [True]


def test_simple_party_and_dates_do_not_use_coordinator(service):
    trip_id = create_trip(service)['trip']['id']
    with patch.object(service, '_coordinator_merge', side_effect=AssertionError('unnecessary model')):
        service.send_message(trip_id, '1位成人和1位儿童')
        view = service.send_message(trip_id, '2026-11-06至2026-11-08')
    assert view['requirements']['travelers']['children'] == 1
    assert view['draft'] is None


def test_raising_budget_reuses_days_but_still_validates(service):
    from app.agents.validator import ValidatorAgent
    trip_id = draft(service)
    before = service.view(trip_id)['draft']
    validate = ValidatorAgent.validate
    calls = []
    def observed(self, **kwargs):
        calls.append(kwargs['budget'].limit)
        return validate(self, **kwargs)
    with patch.object(PlannerAgent, 'plan', side_effect=AssertionError('unnecessary itinerary generation')), patch.object(ValidatorAgent, 'validate', observed):
        service.update_requirements(trip_id, {'budget': 8000})
        view = service.execute_conditions(trip_id)
    assert calls == [8000]
    assert view['draft']['days'] == before['days']
    assert view['draft']['budget']['limit'] == 8000
    assert view['condition_updates']['last_update']['cost_after'] == view['draft']['budget']['total']
