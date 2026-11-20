"""预算 ReAct 使用合成模型动作、供应商报价和地图结果，不调用实网。"""
from copy import deepcopy
from datetime import timedelta

import pytest

from app.agents.budget_repair import BudgetRepair
from app.agents.react import ReactAction
from app.domain.hotel_quotes import itinerary_quote, stay_binding
from app.domain.models import GeoPoint, HotelQuote, RouteLeg, TripRequirements, now_local
from app.domain.rules import build_budget, validate_itinerary
from app.errors import ToolError
from tests.helpers import FULL_REQ, create_trip


class Map:
    def __init__(self, *, transit_minutes=5, fail=False, missing_fare=False,transit_fare=1):
        self.calls = 0
        self.transit_minutes, self.fail, self.missing_fare = transit_minutes, fail, missing_fare
        self.transit_fare=transit_fare

    def geocode(self, name, city):
        return GeoPoint(name=name, lat=30.247, lon=120.148)

    def driving_route(self, origin, destination):
        return RouteLeg(from_name=origin.name, to_name=destination.name, mode='taxi',
                        minutes=5, distance_km=2, cost_estimate=35, fact_type='tool_fact')

    def walking_route(self,origin,destination):
        return RouteLeg(from_name=origin.name,to_name=destination.name,mode='walk',minutes=5,
                        distance_km=.5,cost_estimate=0,fact_type='tool_fact')

    def transit_route(self, origin, destination, city, departure):
        self.calls += 1
        if self.fail:
            raise ToolError('amap_no_transit', '合成路线失败')
        return RouteLeg(from_name=origin.name, to_name=destination.name, mode='transit',
            minutes=self.transit_minutes, distance_km=2,
            cost_estimate=None if self.missing_fare else self.transit_fare, fact_type='tool_fact')


class Model:
    available = True

    def __init__(self, actions):
        self.actions, self.payloads = list(actions), []

    def invoke_action(self, **kwargs):
        self.payloads.append(deepcopy(kwargs['payload']))
        action = self.actions.pop(0)
        return action(kwargs['payload']) if callable(action) else action

    def invoke_json(self, **kwargs):
        assert kwargs['agent'] == 'validator'
        return kwargs['schema'].model_validate({'issues': []})


def action(tool, **arguments):
    return ReactAction(action='call_tool', tool=tool, arguments=arguments)


def setup(service, *, booked=True, gap=30, amap=None, scope=None):
    req = deepcopy(FULL_REQ)
    req.update(allowed_modes=['flight'], max_transfers=0)
    req['hotel']['booked'] = booked
    trip_id = create_trip(service, req)['trip']['id']
    view = service.respond(trip_id, 'confirm', {})
    assert view['draft']
    state = service.workflow.get_state(trip_id)
    bound = TripRequirements.model_validate(state['requirements'])
    bound.budget = view['draft']['budget']['total'] - gap
    state['requirements'] = bound.model_dump(mode='json')
    if scope is not None:
        state['scope'] = scope
    rt = service.workflow._runtime(state)
    return BudgetRepair(service.settings, rt, bound, state, amap or Map())


def quote(engine, **updates):
    binding = stay_binding(engine.req, engine.current.outbound, engine.current.inbound)
    return HotelQuote(**{**binding, 'quote_id': 'hotel-1', 'hotel_name': '合成同标准酒店',
        'room_type': '双床房', 'total_price': 1400, 'currency': 'CNY', 'available': True, 'price_complete': True,
        'location': GeoPoint(name='合成同标准酒店', lat=30.247, lon=120.148),
        'source_name': '本地合成报价源', 'retrieved_at': now_local(),
        'valid_until': now_local() + timedelta(minutes=10), **updates})


def last_candidate(payload):
    return next(row['observation']['data']['candidate_id'] for row in reversed(payload['action_log'])
                if row.get('observation', {}).get('data', {}).get('accepted'))


def test_public_transport_then_code_evaluation_balances_budget(service):
    engine = setup(service)
    before = deepcopy(engine.state['days'])
    model = Model([action('budget_query_public_transport'), action('budget_evaluate'),
                   ReactAction(action='finish', status='completed')])
    result = engine.run(model)
    assert result['budget']['total'] <= engine.req.budget
    assert result['budget']['complete']
    assert result['budget_react']['status'] == 'completed'
    assert engine.state['days'] == before  # 工具只生成候选，未覆盖原行程。
    assert [i for d in result['days'] for i in d['items'] if i['type'] == 'meal'] == [
        i for d in before for i in d['items'] if i['type'] == 'meal']
    assert model.payloads[1]['action_log'][1]['observation']['data']['savings'] > 0


def test_hotel_result_guides_next_public_transport_action_and_combines_savings(service):
    engine = setup(service, booked=False, gap=500,amap=Map(transit_fare=5))
    engine.hotel_provider = lambda *args: [quote(engine)]
    def cheaper_route(payload):
        # 新排程器在换酒店时已查过市内交通；下一次查询返回进一步降价的合成方案。
        engine.amap.transit_fare=1
        return action('budget_query_public_transport',base_id=last_candidate(payload))
    model = Model([action('budget_query_hotels'), action('budget_query_hotel_routes', quote_id='hotel-1'),
        cheaper_route,
        action('budget_evaluate'), ReactAction(action='finish', status='completed')])
    result = engine.run(model)
    assert 'days' in result, result
    hotel_observation = model.payloads[2]['action_log'][-1]['observation']['data']
    assert hotel_observation['remaining_gap'] > 0, hotel_observation
    assert result['budget']['total'] <= engine.req.budget
    assert len(engine.candidates[engine.selected].changes) == 2
    assert itinerary_quote(engine.candidates[engine.selected].days).total_price == 1400
    assert engine.req.hotel.total_price == FULL_REQ['hotel']['total_price']
    assert engine.req.spending_style.value == 'standard'


def test_unconfigured_hotel_tool_fails_but_model_can_choose_transit(service):
    engine = setup(service, booked=False)
    model = Model([action('budget_query_hotels'), action('budget_query_public_transport'),
                   action('budget_evaluate'), ReactAction(action='finish', status='completed')])
    result = engine.run(model)
    assert not result['budget_react']['observations'][0]['ok']
    assert result['budget_react']['observations'][0]['error_code'] == 'hotel_quote_provider_unavailable'
    assert result['budget']['total'] <= engine.req.budget


def test_expensive_hotel_branch_cannot_exhaust_following_public_transport_queries(service):
    engine=setup(service,booked=False)
    engine.hotel_provider=lambda *args:[quote(engine)]
    def long_schedule(candidate,req):
        # 模拟酒店迁移需要查询很多条真实路线；超过该分支额度后，必须留出后续动作额度。
        for _ in range(30):
            engine.route(candidate,req.hotel.location,req.hotel.location,now_local(),'transit')
    engine.schedule=long_schedule
    model=Model([action('budget_query_hotels'),action('budget_query_hotel_routes',quote_id='hotel-1'),
        action('budget_query_public_transport'),action('budget_evaluate'),ReactAction(action='finish',status='completed')])
    result=engine.run(model)
    failed=model.payloads[2]['action_log'][-1]['observation']
    assert not failed['ok'] and failed['error_code']=='budget_route_branch_limit'
    assert result['budget']['total']<=engine.req.budget
    assert result['budget_react']['status']=='completed'
    assert engine.route_counts['public']>0 and engine.route_queries<=24
    assert itinerary_quote(engine.candidates[engine.selected].days) is None


def test_price_only_transport_change_reuses_original_route_and_unknown_markers(service):
    engine=setup(service)
    original=engine.current.outbound
    changed=original.model_copy(deep=True)
    changed.id='new-price';changed.group_price-=100
    changed.segments[0].price_per_person-=100
    changed.segments[0].cabin='新报价席别'
    changed.door_to_door=[]
    refined=engine.refine_transport(engine.current,changed,engine.req)
    assert engine.route_queries==0 and refined.group_price==changed.group_price
    assert refined.arrive_hotel==original.arrive_hotel
    assert refined.verification_pending==original.verification_pending
    assert [s.note for s in refined.door_to_door if s.kind=='main']==['新报价席别']


def test_expired_search_hotel_quote_is_incomplete_without_crashing_budget(service):
    engine=setup(service,booked=False)
    binding=stay_binding(engine.req,engine.current.outbound,engine.current.inbound)
    nights=(binding['check_out']-binding['check_in']).days
    old=quote(engine,price_basis='search_price',nightly_price=700,total_price=700*nights*binding['rooms'],
              available=None,retrieved_at=now_local()-timedelta(minutes=20),valid_until=now_local()-timedelta(minutes=10))
    for day in engine.current.days:
        for item in day.items:
            if item.type=='hotel':item.hotel_quote=old
    budget=build_budget(engine.req,engine.current.days,engine.current.outbound,engine.current.inbound)
    assert not budget.complete and budget.accommodation==0
    assert '住宿' not in budget.estimated_categories
    assert any('过期' in note for note in budget.assumptions)


@pytest.mark.parametrize('minutes,expected', [(-15,False),(0,False),(15,True)])
def test_transport_keeps_local_schedule_when_playable_window_does_not_shrink(service,minutes,expected):
    engine=setup(service)
    candidate=deepcopy(engine.current)
    candidate.outbound.arrive_hotel+=timedelta(minutes=minutes)
    calls=[]
    engine.schedule=lambda *args:calls.append(True)
    before=[i.model_dump() for d in candidate.days for i in d.items if i.route_key]
    engine.sync_transport(candidate)
    assert bool(calls) is expected
    assert [i.model_dump() for d in candidate.days for i in d.items if i.route_key]==before


def test_budget_stop_uses_calculated_amount_instead_of_model_global_minimum_claim(service):
    engine=setup(service)
    result=engine.run(Model([ReactAction(action='finish',status='needs_user_input',summary='最低9999元，必须加预算')]))
    summary=result['budget_react']['summary']
    assert '9999' not in summary and f'{engine.current.budget.total:.0f}' in summary
    assert '不能据此断定必须提高预算' in summary


def test_public_transport_can_reprice_system_generated_local_routes(service):
    from app.domain.itinerary_edit import local_transfer
    engine=setup(service)
    local=[i for day in engine.current.days for i in day.items if local_transfer(i)]
    assert local
    for item in local:
        item.system=True
        item.route_key='system-local-'+item.id
    result=engine.run(Model([action('budget_query_public_transport'),action('budget_evaluate'),
                            ReactAction(action='finish',status='completed')]))
    assert result['budget']['total']<=engine.req.budget
    assert all(any(i['id']==old.id and i['system'] for d in result['days'] for i in d['items']) for old in local)


def test_partial_revision_reuses_hotel_quote_from_its_frozen_base(service):
    engine=setup(service,booked=False)
    engine.hotel_provider=lambda *args:[quote(engine)]
    engine.hotel_quotes()
    chosen=engine.hotel_routes('hotel-1')
    assert chosen['accepted']
    candidate=engine.candidates[chosen['candidate_id']]
    base=service.repo.get_version(engine.state['draft_version_id'])
    base.days,base.budget=candidate.days,candidate.budget
    service.repo.save_version(base)
    state={**engine.state,'mode':'revision','base_version_id':base.id,'scope':[1]}
    result=service.workflow.transport_node(state)
    assert result['initial_hotel_quote']['quote_id']=='hotel-1'
    assert result['initial_hotel_quote']['total_price']==1400


@pytest.mark.parametrize('mode', ['failed', 'missing_fare', 'too_long'])
def test_unavailable_or_time_conflicting_routes_do_not_create_savings(service, mode):
    engine = setup(service, amap=Map(fail=mode == 'failed', missing_fare=mode == 'missing_fare',
                                  transit_minutes=900 if mode == 'too_long' else 5))
    result = engine.run(Model([action('budget_query_public_transport'), action('budget_evaluate'),
                              ReactAction(action='finish', status='completed')]))
    assert 'days' not in result
    assert result['budget_react']['status'] == 'evidence_insufficient'


def test_zero_query_or_no_evaluation_cannot_claim_budget_completed(service):
    engine = setup(service)
    result = engine.run(Model([ReactAction(action='finish', status='completed')]))
    assert result['budget_react']['status'] == 'evidence_insufficient'
    assert 'days' not in result


def test_booked_hotel_and_explicit_taxi_preference_are_preserved(service):
    engine = setup(service)
    with pytest.raises(ToolError, match='酒店'):
        engine.hotel_quotes()
    engine.req.local_transport_preference = 'taxi'
    with pytest.raises(ToolError, match='打车'):
        engine.public_transport()


def test_frozen_dates_are_unchanged(service):
    engine = setup(service, scope=[1])
    before = deepcopy(engine.state['days'])
    result = engine.run(Model([action('budget_query_public_transport'), action('budget_evaluate'),
                              ReactAction(action='finish', status='completed')]))
    assert result['days'][0] == before[0]
    assert result['days'][2] == before[2]


def test_quote_binding_and_expiry_cannot_be_used_as_savings(service):
    engine = setup(service, booked=False)
    engine.hotel_provider = lambda *args: [quote(engine, rooms=2),
        quote(engine, quote_id='expired', valid_until=now_local() - timedelta(seconds=1))]
    result = engine.hotel_quotes()
    assert not result['quotes'] and len(result['rejected']) == 2


def test_budget_candidate_ids_and_extra_arguments_cannot_forge_prices(service):
    engine = setup(service)
    rt = engine.runtime
    result = rt.invoke_tool('repair', engine.tools()['budget_evaluate'], {'candidate_ids': [], 'savings': 10000})
    assert not result.ok and result.error_code == 'tool_invalid_arguments'
    with pytest.raises(ToolError):
        engine.evaluate(['not-a-server-candidate'])
    assert not rt.invoke_tool('planner', engine.tools()['budget_query_hotels'], {}).ok


def test_selected_hotel_price_survives_budget_recalculation_and_requires_evidence(service):
    engine = setup(service, booked=False)
    engine.req.hotel.address = '原酒店地址'
    engine.hotel_provider = lambda *args: [quote(engine, location=GeoPoint(
        name='合成同标准酒店', address='报价酒店地址', lat=30.247, lon=120.148))]
    engine.hotel_quotes()
    found = engine.hotel_routes('hotel-1')
    assert found['accepted'], found
    candidate = engine.candidates[found['candidate_id']]
    assert build_budget(engine.req, candidate.days, candidate.outbound, candidate.inbound).accommodation == 1400
    bad = [e for e in candidate.evidence if e.kind != 'hotel_quote']
    issues = validate_itinerary(engine.req, candidate.days, candidate.budget, bad)
    assert any(i.code == 'hotel_quote_invalid' for i in issues)
    from app.domain.hotel_quotes import itinerary_requirements
    route_req = itinerary_requirements(engine.req, candidate.days)
    assert route_req.hotel.location.name == '合成同标准酒店'
    assert engine.req.hotel.name != route_req.hotel.name
    assert route_req.hotel.address == route_req.hotel.location.address == '报价酒店地址'
    assert engine.req.hotel.address == '原酒店地址'


def test_transport_can_be_compared_and_combined_with_existing_candidate(service):
    from types import SimpleNamespace
    from app.domain.models import TransportQueryResult
    engine = setup(service, gap=100)
    offers = {}
    for option in (engine.current.outbound, engine.current.inbound):
        leg = option.segments[0].model_copy(deep=True)
        leg.price_per_person -= 100
        offers[option.direction] = leg
    engine.service.provider = SimpleNamespace(mode='synthetic', fixture=False,
        search=lambda direction, req: TransportQueryResult(offers=[offers[direction]]))
    result = engine.run(Model([action('budget_query_public_transport'),
        lambda payload: action('budget_compare_transport', base_id=last_candidate(payload)),
        action('budget_evaluate'), ReactAction(action='finish', status='completed')]))
    assert result['budget']['total'] <= engine.req.budget
    assert len(engine.candidates[engine.selected].changes) == 2


def test_one_transport_direction_failure_preserves_other_direction_savings(service):
    from types import SimpleNamespace
    from app.domain.models import TransportQueryResult
    engine=setup(service,gap=100)
    returning=engine.current.inbound.segments[0].model_copy(deep=True)
    returning.price_per_person-=100
    engine.service.provider=SimpleNamespace(mode='synthetic',fixture=False,search=lambda direction,req:
        TransportQueryResult(status='failed',failures=[{'code':'synthetic_channel_failed'}]) if direction=='outbound'
        else TransportQueryResult(offers=[returning]))
    model=Model([action('budget_query_public_transport'),
        lambda p:action('budget_compare_transport',base_id=last_candidate(p)),action('budget_evaluate'),
        ReactAction(action='finish',status='completed')])
    result=engine.run(model)
    assert result['budget']['total']<=engine.req.budget
    observed=model.payloads[2]['action_log'][-1]['observation']
    assert observed['ok'] and observed['data']['candidates']
    assert {'direction':'outbound','code':'synthetic_channel_failed'} in observed['data']['failures']


def test_workflow_budget_repair_revalidates_and_creates_draft_without_auto_accept(service, monkeypatch):
    engine = setup(service)
    state = deepcopy(engine.state)
    state.update(repair_target='planner', repair_count=1, repair_issues=[{'code': 'budget_exceeded'}])
    assert service.workflow._route_validator({**state, 'needs_repair':True}) == 'repair'
    service.settings.offline_demo = False
    model = Model([action('budget_query_public_transport'), action('budget_evaluate'),
                   ReactAction(action='finish', status='completed')])
    monkeypatch.setattr(service.workflow, '_llm', lambda runtime: model)
    monkeypatch.setattr(service.workflow, '_amap', lambda: engine.amap)
    update = service.workflow.repair_node(state)
    assert update['repair_target'] == 'revalidate'
    validated = service.workflow.validator_node({**state, **update})
    assert validated.get('draft_version_id'), validated
    assert service.repo.require_trip(state['trip_id']).accepted_version_id is None


def test_real_model_entry_uses_budget_prompt_and_structured_action_schema(service):
    import json
    from tests.test_agent_framework import make_client
    engine = setup(service)
    client, recording = make_client(service.repo, [json.dumps({'action':'finish','status':'completed'})])
    # 使用同一可信旅行运行，测试完整模型任务入口和上下文组装，模型返回由本地替身提供。
    client.runtime = engine.runtime
    invoke = client.invoke_action
    def checked_invoke(**kwargs):
        try:
            return invoke(**kwargs)
        except Exception as exc:
            raise AssertionError(str(exc)) from exc
    client.invoke_action = checked_invoke
    result = engine.run(client)
    assert result['budget_react']['status'] == 'evidence_insufficient'
    assert '预算平衡' in recording.messages[0][0].content
    sent = json.loads(recording.messages[0][1].content)
    assert sent['available_tools'] and sent['remaining_gap'] > 0
    assert 'requirements' in sent['hard_constraints']


def test_full_budget_model_loop_receives_each_observation(service):
    import json
    from tests.test_agent_framework import make_client
    engine = setup(service)
    replies = [action('budget_query_public_transport'), action('budget_evaluate'),
               ReactAction(action='finish', status='completed')]
    client, recording = make_client(service.repo, [a.model_dump_json() for a in replies])
    client.runtime = engine.runtime
    result = engine.run(client)
    assert result['budget_react']['status'] == 'completed'
    assert result['budget']['total'] <= engine.req.budget
    assert len(recording.messages) == 3
    second = json.loads(recording.messages[1][1].content)
    assert second['action_log'][-1]['observation']['data']['savings'] > 0


@pytest.mark.parametrize('role', ['research', 'transport', 'repair'])
def test_existing_react_roles_retain_goal_tools_and_action_log_in_real_model_context(service, role):
    import json
    from tests.test_agent_framework import make_client
    from app.agents.react import ReactAction
    client, recording = make_client(service.repo, ['{"action":"finish","status":"evidence_insufficient"}'])
    client.invoke_action(agent=role, prompt_name=role+'_react', schema=ReactAction,
        payload={'goal':'合成补查', 'available_tools':[{'name':'synthetic'}],
                 'hard_constraints':{'must_not_change':['预算']}, 'action_log':[], 'budget':{'remaining_rounds':2}})
    sent = json.loads(recording.messages[0][1].content)
    assert sent['goal'] == '合成补查' and sent['available_tools'][0]['name'] == 'synthetic'
    assert 'action_log' in sent and sent['hard_constraints']['must_not_change'] == ['预算']


def test_hotel_quote_is_rechecked_inside_repository_accept_transaction(service):
    from app.domain.models import ItineraryVersion
    from app.tools.transport_freshness import capture_snapshot
    from app.errors import ConflictError
    engine = setup(service, booked=False)
    engine.hotel_provider = lambda *args: [quote(engine)]
    engine.hotel_quotes()
    found = engine.hotel_routes('hotel-1')
    candidate = engine.candidates[found['candidate_id']]
    trip = service.repo.require_trip(engine.runtime.trip_id)
    version = ItineraryVersion(trip_id=trip.id, version_number=99,
        days=candidate.days, budget=candidate.budget, requirements_snapshot=trip.requirements.model_dump(mode='json'))
    version.transport_snapshot = capture_snapshot(service.repo, trip, candidate.days)
    service.repo.save_version(version)
    source = next(e for e in candidate.evidence if e.kind == 'hotel_quote')
    source.valid_until = now_local() - timedelta(seconds=1)
    service.repo.save_evidence([source])
    with pytest.raises(ConflictError) as error:
        service.repo.accept_version(trip.id, version)
    assert error.value.code == 'hotel_quote_expired'


def test_http_quote_gateway_uses_bound_request_and_rejects_bad_contract(service, monkeypatch):
    import httpx
    from app.tools.hotel_quotes import search_hotel_quotes
    engine = setup(service, booked=False)
    engine.settings.hotel_quotes_url = 'https://quotes.example.test/search'
    def respond(request):
        import json
        payload = json.loads(request.content)
        assert payload['city'] == '杭州' and payload['rooms'] == 1
        assert payload['travelers']['adults'] == 2 and payload['spending_style'] == 'standard'
        return httpx.Response(200, json={'quotes':[quote(engine).model_dump(mode='json')]})
    real_client = httpx.Client
    monkeypatch.setattr('app.tools.hotel_quotes.httpx.Client',
        lambda **kwargs: real_client(transport=httpx.MockTransport(respond), **kwargs))
    result = search_hotel_quotes(engine.settings, engine.req, engine.current.outbound, engine.current.inbound)
    assert result[0].total_price == 1400


def test_configured_initial_hotel_quote_unblocks_planning_and_stays_in_plan(service, monkeypatch):
    engine = setup(service, booked=False)
    state = deepcopy(engine.state)
    req = TripRequirements.model_validate(state['requirements'])
    req.hotel.total_price = None
    state['requirements'] = req.model_dump(mode='json')
    service.settings.offline_demo = False
    service.settings.hotel_quotes_url = 'https://quotes.example.test/search'
    from app.tools.transport_service import TransportService, FixtureTransportProvider
    original_init = TransportService.__init__
    def synthetic_transport(instance, *args, **kwargs):
        original_init(instance, *args, **kwargs)
        instance.provider = FixtureTransportProvider()
    monkeypatch.setattr(TransportService, '__init__', synthetic_transport)
    monkeypatch.setattr(service.workflow, '_amap', lambda: engine.amap)
    monkeypatch.setattr('app.tools.hotel_quotes.search_hotel_quotes', lambda *args: [quote(engine)])
    fetched = service.workflow.transport_node(state)
    assert not fetched.get('requires_hotel_quote')
    assert (fetched.get('initial_hotel_quote') or {}).get('total_price') == 1400, fetched
    service.settings.offline_demo = True  # 后续规划使用明确 fixture 规则，不调用真实模型。
    planned = service.workflow.planner_node({**state, **fetched})
    assert planned['budget']['accommodation'] == 1400
    assert any(i.get('hotel_quote') for d in planned['days'] for i in d['items'])
