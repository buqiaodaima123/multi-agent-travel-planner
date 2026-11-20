from copy import deepcopy

from app.agents.transport import TransportAgent
from tests.helpers import create_trip


def prepared(service):
    trip_id = create_trip(service)['trip']['id']
    service.respond(trip_id, 'confirm', {})
    accepted = service.respond(trip_id, 'accept', {})['accepted_version']
    state = service.workflow.get_state(trip_id)
    return {**state, 'base_version_id': accepted['id'], 'mode': 'revision', 'scope': [0, 1, 2]}


def test_changed_outbound_replans_only_first_day_and_preserves_other_items(service, monkeypatch):
    state = prepared(service)
    before = deepcopy(state['days'])
    original = TransportAgent.plan

    def plan(agent, *args, **kwargs):
        bundle = original(agent, *args, **kwargs)
        bundle.outbound.group_price += 10
        bundle.outbound.segments[0].price_per_person += 5
        return bundle

    monkeypatch.setattr(TransportAgent, 'plan', plan)
    update = service.workflow._repair_transport(state)
    assert update['repair_scope'] == [0]
    assert {ev['id'] for ev in state['evidence']} <= {ev['id'] for ev in update['evidence']}
    result = service.workflow.planner_node({**state, **update})
    assert result['days'][1:] == before[1:]
    assert result['repair_scope'] == [] and result['repair_base_days'] == []


def test_no_base_version_explicitly_keeps_full_replan(service):
    state = prepared(service)
    state['base_version_id'] = None
    update = service.workflow._repair_scope(state, [0])
    assert update == {'repair_scope': [], 'repair_base_days': []}
    events = service.repo.list_events(state['trip_id'])
    assert any(ev.payload.get('reason') == 'no_base_version' for ev in events)


def test_changed_poi_facts_only_affect_referencing_dates(service, monkeypatch):
    from app.agents.research import ResearchAgent, ResearchResult
    from app.domain.models import PoiInfo
    state = prepared(service)
    pois = [PoiInfo.model_validate(p) for p in state['pois']]
    target = next(p for p in pois if p.evidence_id and any(
        p.evidence_id in item['evidence_ids'] for day in state['days'] for item in day['items']))
    expected = [day['day_index'] for day in state['days'] if any(
        target.evidence_id in item['evidence_ids'] for item in day['items'])]
    target.reservation_note += '合成预约事实变化'
    monkeypatch.setattr(ResearchAgent, 'run', lambda *args, **kwargs: ResearchResult(pois=pois))
    monkeypatch.setattr(ResearchAgent, 'react_fill', lambda *args, **kwargs: None)
    update = service.workflow._repair_research(state)
    assert update['repair_scope'] == expected
    result = service.workflow.planner_node({**state, **update})
    assert [d for d in result['days'] if d['day_index'] not in expected] == [
        d for d in state['days'] if d['day_index'] not in expected]


def test_route_evidence_identity_change_does_not_replan(service, monkeypatch):
    state = prepared(service)
    original = TransportAgent.plan

    def plan(agent, *args, **kwargs):
        bundle = original(agent, *args, **kwargs)
        for option in (bundle.outbound, bundle.inbound):
            for step in option.door_to_door:
                if step.kind == 'transfer':
                    step.evidence_id = 'synthetic_new_route_reference'
        return bundle

    monkeypatch.setattr(TransportAgent, 'plan', plan)
    update = service.workflow._repair_transport(state)
    assert update['repair_target'] == 'revalidate'
