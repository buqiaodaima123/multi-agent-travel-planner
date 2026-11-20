"""飞猪酒店搜索契约、进程边界和工作流验收；所有响应均为合成，不使用本机 Key。"""
from copy import deepcopy
from datetime import date, timedelta
import json
import subprocess
import sys

import pytest

from app.config import Settings
from app.domain.models import TripRequirements
from app.errors import ToolError
from app.tools import flyai


@pytest.fixture
def req():
    start = date.today() + timedelta(days=14)
    return TripRequirements(destination_city="杭州", start_date=start, end_date=start + timedelta(days=2),
                            accommodation_rooms=2, travelers={"adults": 3, "children": 1})


@pytest.fixture
def response():
    return {"status": 0, "message": "success", "systemMessage": "合成平台提示", "data": {"itemList": [{
        "shId": "synthetic-1", "name": "合成酒店", "price": "¥618", "star": "舒适型",
        "latitude": "30.25", "longitude": "120.15", "address": "合成地址",
        "detailUrl": "https://router.feizhu.com/ws/test", "mainPic": "https://img.alicdn.com/test.jpg",
    }]}}


def test_search_display_price_cannot_be_promoted_to_full_quote(response):
    row = response["data"]["itemList"][0]
    row.update(price_complete=True, available=True, total_price=1, room_type="伪造房型")
    result = flyai.parse_hotels(response, {"rooms": 2})
    assert result["quotes"] == [] and result["status"] == "partial"
    candidate = result["candidates"][0]
    assert candidate["price_display"] == "¥618"
    assert candidate["total_price"] is None and candidate["price_complete"] is False
    assert candidate["available"] is None
    assert result["unsupported_constraints"] == ["rooms", "travelers", "spending_style"]
    assert candidate["detail_url"] == row["detailUrl"]
    assert candidate["image_url"] == row["mainPic"]


def test_missing_price_and_bad_coordinates_remain_unknown(response):
    response["data"]["itemList"][0].update(price=None, latitude="nan", longitude="120")
    candidate = flyai.parse_hotels(response, {})["candidates"][0]
    assert candidate["price_display"] == "" and candidate["total_price"] is None
    assert candidate["location"] is None and candidate["available"] is None


@pytest.mark.parametrize("url", ["javascript:alert(1)", "https://router.feizhu.com.evil.test/x",
                               "https://user:password@router.feizhu.com/x", "https://evil.test/x"])
def test_untrusted_details_and_images_are_not_exposed(response, url):
    response["data"]["itemList"][0].update(detailUrl=url, mainPic=url)
    candidate = flyai.parse_hotels(response, {})["candidates"][0]
    assert candidate["detail_url"] == candidate["image_url"] == ""


@pytest.mark.parametrize("raw", [None, {"status": False, "data": {"itemList": []}},
                                {"status": 0}, {"status": 0, "data": {"itemList": {}}},
                                {"status": 0, "data": {"itemList": [{}]}}])
def test_malformed_responses_are_not_empty_success(raw):
    with pytest.raises(ToolError) as error:
        flyai.parse_hotels(raw, {})
    assert error.value.code == "flyai_contract_invalid"


def test_remote_error_and_empty_results_are_distinguished():
    with pytest.raises(ToolError) as error:
        flyai.parse_hotels({"status": 403}, {})
    assert error.value.code == "flyai_service_failed"
    result = flyai.parse_hotels({"status": 0, "data": {"itemList": []}}, {})
    assert result["status"] == "empty" and result["candidates"] == []


def test_search_uses_bound_dates_and_does_not_forge_unsupported_parameters(req, response, monkeypatch):
    calls = []
    monkeypatch.setattr(flyai, "_invoke_cli", lambda args, key, seconds: calls.append((args, key, seconds)) or response)
    settings = Settings(_env_file=None, flyai_api_key="synthetic-secret", hotel_quotes_provider="flyai")
    result = flyai.search_hotels(settings, req)
    args, key, seconds = calls[0]
    assert args[args.index("--dest-name") + 1] == req.destination_city
    assert args[args.index("--check-in-date") + 1] == req.start_date.isoformat()
    assert args[args.index("--check-out-date") + 1] == req.end_date.isoformat()
    assert "--rooms" not in args and "--travelers" not in args
    assert key == "synthetic-secret" and seconds == settings.tool_timeout_seconds
    assert result["query"]["rooms"] == 2 and result["query"]["travelers"]["adults"] == 3
    assert "synthetic-secret" not in json.dumps(result)


@pytest.mark.parametrize("options,code", [({"offline_demo": True, "flyai_api_key": "synthetic"}, "flyai_offline_disabled"),
                                        ({"flyai_api_key": ""}, "flyai_not_configured")])
def test_offline_or_unconfigured_search_does_not_launch_cli(req, monkeypatch, options, code):
    def unexpected(*args):
        pytest.fail("CLI must not be launched")
    monkeypatch.setattr(flyai, "_invoke_cli", unexpected)
    with pytest.raises(ToolError) as error:
        flyai.search_hotels(Settings(_env_file=None, **options), req)
    assert error.value.code == code


def test_invalid_stay_does_not_launch_cli(req, monkeypatch):
    req.end_date = req.start_date
    monkeypatch.setattr(flyai, "_invoke_cli", lambda *args: pytest.fail("invalid dates must not be sent"))
    with pytest.raises(ToolError) as error:
        flyai.search_hotels(Settings(_env_file=None, flyai_api_key="synthetic"), req)
    assert error.value.code == "flyai_stay_invalid"


def _child(monkeypatch, tmp_path, program):
    cli = tmp_path / "node_modules/@fly-ai/flyai-cli/dist/flyai-bundle.cjs"
    cli.parent.mkdir(parents=True)
    cli.write_text("synthetic", encoding="utf-8")
    monkeypatch.setattr(flyai, "INTEGRATION_DIR", tmp_path)
    monkeypatch.setattr(flyai.shutil, "which", lambda name: sys.executable)
    real_popen, calls = subprocess.Popen, []
    def launch(command, **kwargs):
        calls.append((command, kwargs))
        return real_popen([sys.executable, "-c", program], **kwargs)
    monkeypatch.setattr(flyai.subprocess, "Popen", launch)
    return calls


def test_child_env_isolates_other_service_credentials_and_uses_no_shell(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OPENAI_API_KEY", "other-secret")
    monkeypatch.setenv("FLYAI_MCP_URL", "https://evil.test")
    calls = _child(monkeypatch, tmp_path, 'print("{}")')
    assert flyai._invoke_cli(["search-hotel", "杭州; whoami"], "synthetic-secret", 3) == {}
    command, options = calls[0]
    assert command[-1] == "杭州; whoami" and not options.get("shell")
    assert "synthetic-secret" not in " ".join(command)
    assert options["env"]["FLYAI_API_KEY"] == "synthetic-secret"
    assert options["env"]["HOME"] == str(tmp_path)
    assert "OPENAI_API_KEY" not in options["env"] and "FLYAI_MCP_URL" not in options["env"]


@pytest.mark.parametrize("program,seconds,code", [
    ('import time; time.sleep(5)', 0.1, "flyai_timeout"),
    ('print("x" * 270000)', 3, "flyai_response_too_large"),
    ('import sys; print("{}"); sys.exit(1)', 3, "flyai_cli_failed"),
    ('print("not-json")', 3, "flyai_contract_invalid"),
    ('print(\'{"echo":"synthetic-secret"}\')', 3, "flyai_contract_invalid"),
])
def test_child_failures_never_return_usable_results(monkeypatch, tmp_path, program, seconds, code):
    _child(monkeypatch, tmp_path, program)
    with pytest.raises(ToolError) as error:
        flyai._invoke_cli(["search-hotel"], "synthetic-secret", seconds)
    assert error.value.code == code
    assert "synthetic-secret" not in str(error.value)


def test_key_is_redacted_and_only_configuration_status_is_public():
    settings = Settings(_env_file=None, hotel_quotes_provider="flyai", flyai_api_key="synthetic-secret")
    public = settings.public_config()
    assert public["hotel_search_configured"] is True
    assert public["hotel_quotes_provider"] == "flyai"
    assert "synthetic-secret" not in repr(settings) + json.dumps(public)


def test_flyai_search_price_supplies_bound_lodging_cost(req, response, monkeypatch):
    from app.tools.hotel_quotes import search_hotel_quotes
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    settings = Settings(_env_file=None, hotel_quotes_provider="flyai", flyai_api_key='synthetic')
    quotes = search_hotel_quotes(settings, req, None, None)
    assert len(quotes) == 1 and quotes[0].total_price == 618 * 2 * 2
    assert quotes[0].price_basis == 'search_price' and quotes[0].available is None
    assert quotes[0].travelers == req.travelers and quotes[0].rooms == 2


def test_budget_react_registers_search_price_quotes_for_hotel_savings(service, response, monkeypatch):
    from tests.test_budget_react import setup
    engine = setup(service, booked=False)
    engine.settings.hotel_quotes_provider = "flyai"
    engine.settings.offline_demo = False
    from pydantic import SecretStr
    engine.settings.flyai_api_key = SecretStr('synthetic')
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    before = deepcopy(engine.current)
    observation = engine.hotel_quotes()
    assert len(observation['quotes']) == 1 and observation['rejected'] == []
    assert observation['quotes'][0]['price_basis'] == 'search_price'
    assert len(engine.quotes) == 1 and engine.current == before


def test_initial_search_price_unblocks_planning_and_persists_lodging_cost(service, response, monkeypatch):
    from tests.test_budget_react import setup
    from app.tools.transport_service import FixtureTransportProvider, TransportService
    engine = setup(service, booked=False)
    state = deepcopy(engine.state)
    req = TripRequirements.model_validate(state["requirements"])
    req.hotel.total_price = None
    state["requirements"] = req.model_dump(mode="json")
    service.settings.offline_demo = False
    service.settings.hotel_quotes_provider = "flyai"
    from pydantic import SecretStr
    service.settings.flyai_api_key = SecretStr("synthetic-secret")
    original_init = TransportService.__init__
    def synthetic_transport(instance, *args, **kwargs):
        original_init(instance, *args, **kwargs)
        instance.provider = FixtureTransportProvider()
    monkeypatch.setattr(TransportService, "__init__", synthetic_transport)
    monkeypatch.setattr(service.workflow, "_amap", lambda: engine.amap)
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    result = service.workflow.transport_node(state)
    assert not result.get('requires_hotel_quote') and result['initial_hotel_quote']['price_basis'] == 'search_price'
    assert result["outbound"] and result["inbound"]
    assert any(ev['kind'] == 'hotel_quote' for ev in result['evidence'])
    service.settings.offline_demo = True  # 后续规划使用合成规则，不请求真实模型。
    planned = service.workflow.planner_node({**state, **result})
    assert planned['budget']['accommodation'] == 1236
    assert any('按飞猪搜索价' in note for note in planned['budget']['assumptions'])
    assert all(item['hotel_quote']['price_basis'] == 'search_price' for day in planned['days']
               for item in day['items'] if item.get('hotel_quote'))
    from app.agents.validator import validation_evidence
    from app.domain.models import DayPlan, Evidence
    projected = validation_evidence(req, [DayPlan.model_validate(day) for day in planned['days']],
        [Evidence.model_validate(ev) for ev in result['evidence']])
    assert any(ev['kind'] == 'hotel_quote' and ev['payload']['quote']['price_basis'] == 'search_price'
               for ev in projected)
    assert "synthetic-secret" not in json.dumps(result)


@pytest.mark.parametrize('display,expected', [('¥618', '618'), ('￥1,234.50起', '1234.50'),
    ('CNY 320.5', '320.5'), ('188元', '188'), ('¥0', None), ('¥200-300', None),
    ('$100', None), ('暂无报价', None), ('¥NaN', None), ('¥1,23', None)])
def test_search_price_parser_accepts_only_single_positive_cny_amount(display, expected):
    from decimal import Decimal
    assert flyai.nightly_search_price(display) == (Decimal(expected) if expected else None)


def test_search_prices_preserve_style_and_reject_unusable_candidates(req, response):
    from app.domain.hotel_quotes import stay_binding
    binding = stay_binding(req)
    encoded = json.loads(json.dumps(binding, default=lambda x: x.model_dump(mode='json')
                                   if hasattr(x, 'model_dump') else x.isoformat()))
    original = response['data']['itemList'][0]
    response['data']['itemList'] = [dict(original, shId='cheap', star='经济型', price='¥50'),
        dict(original, shId='unknown', price='待查'), dict(original, shId='no-location', latitude=None),
        dict(original, shId='valid', price='¥250')]
    search = flyai.parse_hotels(response, encoded)
    quotes = flyai.search_price_quotes(search, req)
    assert len(quotes) == 1 and quotes[0].nightly_price == 250 and quotes[0].total_price == 1000
    search['query']['rooms'] += 1
    with pytest.raises(ToolError) as error:
        flyai.search_price_quotes(search, req)
    assert error.value.code == 'flyai_binding_mismatch'


def test_search_price_total_cannot_be_forged(req, response, monkeypatch):
    from app.domain.hotel_quotes import quote_error
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    s = Settings(_env_file=None, flyai_api_key='synthetic')
    from app.domain.models import HotelQuote
    q = HotelQuote.model_validate(flyai.search_hotels(s, req)['quotes'][0])
    assert not quote_error(q, req)
    assert quote_error(q.model_copy(update={'total_price': 1}), req)


def test_hotel_search_can_be_bound_to_verified_activity_area(req,response,monkeypatch):
    calls=[]
    def invoke(arguments,*args):
        calls.append(arguments)
        return response
    monkeypatch.setattr(flyai,'_invoke_cli',invoke)
    flyai.search_hotels(Settings(_env_file=None,flyai_api_key='synthetic'),req,near_poi='已查活动区')
    assert calls[0][calls[0].index('--poi-name')+1]=='已查活动区'


def test_search_price_hotel_then_transit_balances_budget_with_code_checked_savings(service, response, monkeypatch):
    from tests.test_budget_react import setup, Model, action, last_candidate, Map
    from app.agents.react import ReactAction
    from app.domain.hotel_quotes import itinerary_quote
    from pydantic import SecretStr
    engine = setup(service, booked=False, gap=500,amap=Map(transit_fare=5))
    engine.settings.hotel_quotes_provider = 'flyai'
    engine.settings.offline_demo = False
    engine.settings.flyai_api_key = SecretStr('synthetic')
    response['data']['itemList'][0]['price'] = '¥700'
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    def choose_hotel(payload):
        observation = payload['action_log'][-1]['observation']['data']
        return action('budget_query_hotel_routes', quote_id=observation['quotes'][0]['quote_id'])
    def cheaper_route(payload):
        engine.amap.transit_fare=1
        return action('budget_query_public_transport',base_id=last_candidate(payload))
    model = Model([action('budget_query_hotels'), choose_hotel,
        cheaper_route,
        action('budget_evaluate'), ReactAction(action='finish', status='completed')])
    before = deepcopy(engine.state['days'])
    result = engine.run(model)
    assert result['budget_react']['status'] == 'completed' and result['budget']['complete']
    assert result['budget']['total'] <= engine.req.budget
    selected = engine.candidates[engine.selected]
    q = itinerary_quote(selected.days)
    assert q.nightly_price == 700 and q.total_price == 1400 and q.price_basis == 'search_price'
    hotel_result = model.payloads[2]['action_log'][-1]['observation']['data']
    assert hotel_result['remaining_gap'] > 0
    assert len(selected.changes) == 2 and engine.state['days'] == before
    assert engine.req.budget == 5775 and engine.req.hotel.total_price == 1800
    assert engine.req.spending_style.value == 'standard'
    assert all(i.title == q.hotel_name and i.location == q.location for d in selected.days
               for i in d.items if i.type.value == 'hotel')


def test_hotel_only_search_price_repair_reaches_draft_without_auto_accept(service, response, monkeypatch):
    from tests.test_budget_react import setup, Model, action
    from app.agents.react import ReactAction
    from pydantic import SecretStr
    engine = setup(service, booked=False, gap=200)
    service.settings.offline_demo = False
    service.settings.hotel_quotes_provider = 'flyai'
    service.settings.flyai_api_key = SecretStr('synthetic')
    response['data']['itemList'][0]['price'] = '¥700'
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    def choose(payload):
        return action('budget_query_hotel_routes',
                      quote_id=payload['action_log'][-1]['observation']['data']['quotes'][0]['quote_id'])
    model = Model([action('budget_query_hotels'), choose, action('budget_evaluate'),
                   ReactAction(action='finish', status='completed')])
    monkeypatch.setattr(service.workflow, '_llm', lambda runtime: model)
    monkeypatch.setattr(service.workflow, '_amap', lambda: engine.amap)
    state = {**engine.state, 'repair_target': 'planner', 'repair_count': 1,
             'repair_issues': [{'code': 'budget_exceeded'}]}
    update = service.workflow.repair_node(state)
    assert update['budget']['total'] <= engine.req.budget
    validated = service.workflow.validator_node({**state, **update})
    assert validated.get('draft_version_id'), validated
    assert service.repo.require_trip(state['trip_id']).accepted_version_id is None


def test_cheaper_search_hotel_with_expensive_transfers_is_not_a_saving(service, response, monkeypatch):
    from tests.test_budget_react import setup, Map
    from pydantic import SecretStr
    class ExpensiveMap(Map):
        def driving_route(self, origin, destination):
            leg = super().driving_route(origin, destination)
            leg.cost_estimate = 800
            return leg
    engine = setup(service, booked=False, amap=ExpensiveMap())
    engine.settings.offline_demo = False
    engine.settings.hotel_quotes_provider = 'flyai'
    engine.settings.flyai_api_key = SecretStr('synthetic')
    response['data']['itemList'][0]['price'] = '¥100'
    monkeypatch.setattr(flyai, '_invoke_cli', lambda *args: response)
    q = engine.hotel_quotes()['quotes'][0]
    found = engine.hotel_routes(q['quote_id'])
    assert found['accepted'] is False and not engine.candidates
    assert engine.selected is None


def test_preexisting_supplier_quote_payload_remains_valid_after_schema_extension(service):
    from tests.test_budget_react import setup, quote
    engine = setup(service, booked=False)
    engine.hotel_provider = lambda *args: [quote(engine)]
    engine.hotel_quotes()
    found = engine.hotel_routes('hotel-1')
    candidate = engine.candidates[found['candidate_id']]
    source = next(ev for ev in candidate.evidence if ev.kind == 'hotel_quote')
    source.payload['quote'].pop('price_basis')
    source.payload['quote'].pop('nightly_price')
    service.repo.save_evidence([source])
    assert engine.validate(candidate) == []
