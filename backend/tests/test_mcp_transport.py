"""用 HTTP 协议替身经过官方 SDK 验收；这些合成字段不是已验证的供应商响应样例。"""

from copy import deepcopy
from datetime import date, datetime, timedelta
import asyncio
import json
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import httpx
import pytest

from app.config import Settings
from app.domain.models import Trip, TripRequirements, TravelerGroup, TransportOffer
from app.tools.adapters import create_transport_search_tool
from app.tools.base import RunContext
from app.tools.tripmatch import MCPTransportProvider
from app.tools.transport_contracts import ResponseContract, parse_offers
from app.tools.transport_service import TransportService
from app.mcp.client import result_payload
from app.tools.tripmatch_profiles import TRAIN, FLIGHT
from mcp.types import CallToolResult


SYNTHETIC_CONTRACT = {
    "version": "synthetic_test_1", "amount_unit": "major", "price_basis": "adult",
    "response_schema": {"type": "object", "required": ["items"], "properties": {"items": {"type": "array", "items": {"type": "object"}}}},
    "records_path": ["items"],
    "fields": {name: ["row", key] for name, key in {
        "code": "number", "from_station": "from", "to_station": "to", "depart": "departure", "arrive": "arrival",
        "cabin": "seat", "price": "total", "currency": "ccy", "tax_included": "tax", "price_complete": "all_in",
        "seats": "remaining", "availability": "availability", "quote_id": "quote", "valid_until": "expires"}.items()},
    "availability_values": {"有": "available", "无": "sold_out"},
}


def request():
    """多城市合成行程，日期与服务请求由测试明确给定。"""
    return TripRequirements(origin_city="北京", destination_city="成都", start_date=date(2026, 11, 6),
                            end_date=date(2026, 11, 8), duration_days=3, allowed_modes=["flight", "train"])


def row(mode="flight", *, day="2026-11-06", **overrides):
    """模拟全价记录，仅用于结构和业务契约测试，不作为真实票价。"""
    return {"number": "MU1001" if mode == "flight" else "G1001", "from": "测试出发站", "to": "测试到达站",
            "departure": day + "T08:00:00+08:00", "arrival": day + "T10:00:00+08:00", "seat": "测试席别",
            "total": 300, "ccy": "CNY", "tax": True, "all_in": True, "remaining": 9, "quote": "synthetic", **overrides}


class MCPServer:
    """实现最小 JSON-RPC HTTP 服务，实际由官方 ClientSession 初始化、发现和调用。"""

    def __init__(self, *, train_names="old", failures=None, sse=False, delay=0, drift=False):
        """控制错误/协议形态；每个请求记录用于核对实际参数和付费调用次数。"""
        self.calls, self.headers = [], []
        self.failures, self.sse, self.delay = failures or {}, sse, delay
        train = "searchTrainTicketsByCity" if train_names == "new" else "searchTrainTickets"
        train_fields = ["from", "to", "date"] if train_names == "new" else ["from_city", "to_city", "date"]
        self.tools = [self.tool("getFlightPriceByCities", ["wrong"] if drift else ["dep_city", "arr_city", "dep_date"]),
                      self.tool(train, train_fields), self.tool("delete_all_user_data", [])]

    @staticmethod
    def tool(name, fields):
        """服务包含一个不允许的工具，验证发现能力并不授予模型或业务新的权限。"""
        return {"name": name, "inputSchema": {"type": "object", "required": fields,
            "additionalProperties": False, "properties": {key: {"type": "string"} for key in fields}}}

    async def handle(self, req):
        """同时支持 JSON 与 SSE 响应，未发生实际网络访问。"""
        self.headers.append(dict(req.headers))
        if req.method == "DELETE":
            return httpx.Response(204)
        body = json.loads(req.content)
        if "id" not in body:
            return httpx.Response(202)
        method = body["method"]
        if method == "initialize":
            result = {"protocolVersion": "2025-03-26", "capabilities": {"tools": {}},
                      "serverInfo": {"name": "synthetic-tripmatch", "version": "1"}}
        elif method == "tools/list":
            result = {"tools": self.tools}
        elif method == "tools/call":
            name, args = body["params"]["name"], body["params"]["arguments"]
            self.calls.append((name, args))
            if self.delay:
                await asyncio.sleep(self.delay)
            content = self.failures.get(name)
            if content is None:
                mode = "flight" if name == "getFlightPriceByCities" else "train"
                day = args.get("dep_date", args.get("date"))
                content = json.dumps({"items": [row(mode, day=day)]}, ensure_ascii=False)
            result = {"content": [{"type": "text", "text": content}]}
        else:
            raise AssertionError(method)
        response = {"jsonrpc": "2.0", "id": body["id"], "result": result}
        if self.sse:
            return httpx.Response(200, text="event: message\ndata: " + json.dumps(response) + "\n\n",
                                  headers={"content-type": "text/event-stream"})
        return httpx.Response(200, json=response)


def invoke(repo, server, *, req=None, direction="outbound", location_resolver=None, **overrides):
    """穿过生产 @tool、预算账本、MCP SDK 和真实结果解析的完整调用边界。"""
    trip = repo.create_trip(Trip(requirements=req or request()))
    repo.create_run("run_mcp", trip.id, "real", "v2")
    values = {"offline_demo": False, "transport_provider": "mcp", "tripmate_mcp_url": "https://synthetic.invalid/mcp",
        "tripmate_mcp_token": "synthetic-key", "tripmate_city_codes": {"北京": "BJS", "成都": "CTU"},
        "tripmate_contracts": {name: deepcopy(SYNTHETIC_CONTRACT) for name in
            ("getFlightPriceByCities", "searchTrainTickets", "searchTrainTicketsByCity")}}
    settings = Settings(_env_file=None, **{**values, **overrides})
    runtime = RunContext(repo, trip.id, "run_mcp", settings=settings)
    provider = MCPTransportProvider(settings, transport=httpx.MockTransport(server.handle),location_resolver=location_resolver)
    tool = create_transport_search_tool(provider, lambda: trip.requirements, trip_id=trip.id)
    result = runtime.invoke_tool("transport", tool, {"direction": direction})
    return result, runtime


@pytest.mark.parametrize("train_names,sse", [("old", False), ("new", True)])
def test_sdk_auth_discovery_arguments_and_contract(repo, train_names, sse):
    """实经 SDK 核对 Header、航空代码、铁路新旧参数、SSE 和来源追踪。"""
    server = MCPServer(train_names=train_names, sse=sse)
    result, runtime = invoke(repo, server)
    assert result.ok and len(result.data["offers"]) == 2
    assert server.calls[0] == ("getFlightPriceByCities", {"dep_city": "BJS", "arr_city": "CTU", "dep_date": "2026-11-06"})
    assert server.headers[0]["x-api-key"] == "synthetic-key" and "authorization" not in server.headers[0]
    assert result.data["offers"][0]["quote_request_id"]
    assert all(name != "delete_all_user_data" for name, _ in server.calls)
    with repo.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM mcp_requests WHERE business=1").fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(DISTINCT parent_call_id) FROM mcp_requests").fetchone()[0] == 1
    assert repo.get_run(runtime.run_id)["tool_calls"] == 1


@pytest.mark.parametrize('stage', ['initialize', 'tools/list'])
def test_setup_timeout_reconnects_once_before_any_business_query(repo, stage):
    class SlowSetup(MCPServer):
        attempts = 0
        async def handle(self, req):
            if req.method == 'POST':
                message = json.loads(req.content)
                if message.get('method') == stage:
                    self.attempts += 1
                    if self.attempts == 1:
                        await asyncio.sleep(1)
            return await super().handle(req)
    server = SlowSetup()
    req = request(); req.allowed_modes = ['train']
    result, runtime = invoke(repo, server, req=req, mcp_setup_timeout_seconds=.5,
                              transport_tool_timeout_seconds=20)
    assert result.ok and server.attempts == 2
    assert len(server.calls) == 1
    with repo.db.connect() as conn:
        count, credits = conn.execute('SELECT count(*),sum(reserved_credits) FROM mcp_requests WHERE business=1').fetchone()
        assert count == 1 and credits == runtime.settings.transport_call_cost_credits
    stages = [e for e in repo.list_events(runtime.trip_id) if e.event_type == 'mcp_request']
    assert any(e.payload['method'] == stage and e.payload['status'] == 'failed' for e in stages)
    assert all(e.duration_ms >= 0 and 'arguments' not in e.payload for e in stages)


def test_repeated_setup_timeout_is_bounded_and_sends_no_paid_query(repo):
    class Unavailable(MCPServer):
        attempts = 0
        async def handle(self, req):
            if req.method == 'POST' and json.loads(req.content).get('method') == 'initialize':
                self.attempts += 1
                await asyncio.sleep(1)
            return await super().handle(req)
    server = Unavailable()
    req = request();req.allowed_modes = ['train']
    result, runtime = invoke(repo, server, req=req, mcp_setup_timeout_seconds=.5,
                              transport_tool_timeout_seconds=20)
    assert not result.ok and result.error_code == 'mcp_setup_timeout'
    assert server.attempts == 2 and not server.calls
    with repo.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM mcp_requests WHERE business=1').fetchone()[0] == 0


def test_paid_query_timeout_does_not_reconnect_or_resend(repo):
    class SlowQuote(MCPServer):
        initializes = 0
        async def handle(self, req):
            if req.method == 'POST' and json.loads(req.content).get('method') == 'initialize':
                self.initializes += 1
            return await super().handle(req)
    server = SlowQuote(delay=1)
    req = request(); req.allowed_modes = ['train']
    result, runtime = invoke(repo, server, req=req, transport_tool_timeout_seconds=.5)
    assert not result.ok and result.error_code in {'tool_timeout','mcp_timeout'}
    assert len(server.calls) == 1 and server.initializes == 1
    with repo.db.connect() as conn:
        assert conn.execute('SELECT count(*) FROM mcp_requests WHERE business=1').fetchone()[0] == 1


@pytest.mark.parametrize('status,code', [(401,'mcp_auth_failed'), (403,'mcp_access_denied')])
def test_setup_auth_failure_is_not_retried(repo, status, code):
    class Denied(MCPServer):
        initializes = 0
        async def handle(self, req):
            if req.method == 'POST' and json.loads(req.content).get('method') == 'initialize':
                self.initializes += 1
                return httpx.Response(status)
            return await super().handle(req)
    server = Denied()
    result, _ = invoke(repo, server)
    assert not result.ok and result.error_code == code
    assert server.initializes == 1 and not server.calls


def test_cancelled_setup_never_reconnects_or_sends_quote(repo):
    class Cancelled(MCPServer):
        initializes = 0
        async def handle(self, req):
            if req.method == 'POST' and json.loads(req.content).get('method') == 'initialize':
                self.initializes += 1
                with repo.db.connect() as conn:
                    conn.execute("UPDATE tool_executions SET status='cancelled' WHERE status='running'")
            return await super().handle(req)
    server = Cancelled()
    result, _ = invoke(repo, server)
    assert not result.ok and result.error_code == 'tool_cancelled'
    assert server.initializes == 1 and not server.calls


def test_setup_connection_reset_reconnects_without_logging_exception_body(repo):
    class Reset(MCPServer):
        initializes = 0
        async def handle(self, req):
            if req.method == 'POST' and json.loads(req.content).get('method') == 'initialize':
                self.initializes += 1
                if self.initializes == 1:
                    raise httpx.ConnectError('private-key-in-exception')
            return await super().handle(req)
    server=Reset()
    req=request();req.allowed_modes=['train']
    result,runtime=invoke(repo,server,req=req)
    assert result.ok and server.initializes==2 and len(server.calls)==1
    assert 'private-key-in-exception' not in json.dumps([e.model_dump(mode='json') for e in repo.list_events(runtime.trip_id)])


@pytest.mark.parametrize("failure", ["Error executing tool: upstream unavailable", "Error: invalid date", "not json"])
def test_one_channel_failure_preserves_other_channel(repo, failure):
    """普通文本错误也不能当成空查询，另一渠道的已验证候选仍保留为部分结果。"""
    server = MCPServer(failures={"getFlightPriceByCities": failure})
    result, _ = invoke(repo, server)
    assert result.ok and result.status == "partial"
    assert len(result.data["offers"]) == 1 and result.data["offers"][0]["mode"] == "train"
    assert result.data["failures"][0]["mode"] == "flight"
    with repo.db.connect() as conn:
        assert conn.execute("SELECT status FROM mcp_requests WHERE tool_name='getFlightPriceByCities'").fetchone()[0] == "failed"


@pytest.mark.parametrize('message',['余额不足，请前往控制台充值','Insufficient balance','Insufficient credits'])
def test_supplier_balance_failure_is_classified_and_stops_further_paid_calls(repo,message):
    server=MCPServer(failures={'getFlightPriceByCities':'Error executing tool: '+message+' synthetic-key https://secret.invalid/?token=private'})
    result,runtime=invoke(repo,server)
    assert not result.ok and result.error_code=='mcp_supplier_insufficient_balance'
    assert '余额不足' in result.error_message and 'synthetic-key' not in str(result.data)
    assert len(server.calls)==1
    req=request();req.allowed_modes=['train']
    provider=MCPTransportProvider(runtime.settings,transport=httpx.MockTransport(server.handle))
    second=runtime.invoke_tool('transport',create_transport_search_tool(provider,lambda:req,trip_id=runtime.trip_id),{'direction':'return'})
    assert not second.ok and second.error_code=='mcp_supplier_insufficient_balance'
    assert len(server.calls)==1
    with repo.db.connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM mcp_requests WHERE business=1').fetchone()[0]==1


def test_balance_words_in_successful_json_are_not_treated_as_supplier_failure():
    raw=CallToolResult(content=[{'type':'text','text':'{"note":"余额不足只是本条记录的说明","items":[]}'}])
    assert result_payload(raw,SimpleNamespace(name='searchTrainTickets',outputSchema=None))['items']==[]


@pytest.mark.parametrize("options,code", [
    ({"tripmate_contracts": {}}, "mcp_response_contract_required"),
    ({"tripmate_city_codes": {"北京":"未核实"}}, "transport_city_code_required"),
    ({"transport_max_queries": 1}, "mcp_request_budget_exceeded"),
    ({"transport_max_cost_credits": 0}, "mcp_request_budget_exceeded"),
])
def test_configuration_and_paid_request_budget(repo, options, code):
    """无契约不付费；一次父工具下每个实际远端请求独立受额度限制。"""
    server = MCPServer()
    result, _ = invoke(repo, server, **options)
    assert code in {item["code"] for item in result.data["failures"]}
    if "tripmate_contracts" in options or options.get("transport_max_cost_credits") == 0:
        assert server.calls == []
    elif "tripmate_city_codes" in options:
        assert len(server.calls) == 1 and server.calls[0][0] == "searchTrainTickets"
    else:
        assert len(server.calls) == 1


def test_schema_drift_is_not_guessed_or_sent(repo):
    """发现到未知必填字段时不尝试相似名字，仍可完成其他已匹配渠道。"""
    server = MCPServer(drift=True)
    result, _ = invoke(repo, server)
    assert result.status == "partial" and len(server.calls) == 1
    assert result.data["failures"][0]["code"] == "mcp_input_contract_invalid"


def test_sdk_timeout_discards_late_result(repo):
    """真正的异步服务超时取消等待，不接受底层迟到响应。"""
    result, _ = invoke(repo, MCPServer(delay=0.2), transport_tool_timeout_seconds=0.08)
    assert not result.ok and result.data is None
    assert result.error_code in {"tool_timeout", "mcp_timeout"}


def test_unknown_price_seats_and_cross_midnight_are_preserved():
    """未注明税费、仅说有票、跨日到达不产生全价或精确余票的假象。"""
    contract = ResponseContract.model_validate(SYNTHETIC_CONTRACT)
    record = row(tax=None, all_in=None, remaining=None, availability="有", arrival="2026-11-07T01:00:00+08:00")
    offers, invalid = parse_offers({"items": [record]}, contract, direction="outbound", source="北京", target="成都",
        travel_date=date(2026, 11, 6), mode="flight", request_id="synthetic", refresh_seconds=300)
    assert invalid == 0 and offers[0].arrive.date() == date(2026, 11, 7)
    assert offers[0].tax_included is None and not offers[0].price_complete
    assert offers[0].seats_available is None and offers[0].availability_status == "available"


def test_child_price_and_cabins_are_not_collapsed(settings, repo):
    """成人价不冒充儿童全价，同班次不同席别保留不同候选。"""
    req = request()
    contract = ResponseContract.model_validate(SYNTHETIC_CONTRACT)
    offers, _ = parse_offers({"items": [row(seat="二等座"), row(seat="一等座", total=500)]}, contract,
        direction="outbound", source=req.origin_city, target=req.destination_city, travel_date=req.start_date,
        mode="train", request_id="synthetic", refresh_seconds=300)
    service = TransportService(settings, None)
    assert len(service._combine(offers, req, "outbound")) == 2
    req.travelers = TravelerGroup(adults=1, children=1)
    option = service._build_option(offers[:1], req, "outbound")
    assert option.group_price is None and not option.price_complete and not option.bookable


def test_observed_train_profile_parses_safe_literals_without_claiming_full_price():
    """复现实网观察到的字段形态；值全部合成，票数上限和零价格保持未知。"""
    start = int(datetime(2026, 11, 6, 8, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    payload = {"code": 200, "data": {"code": 0, "data": [{"trainNumber": "G0000", "fromStation": "合成始发站",
        "toStation": "合成终到站", "fromTimeStamp": start, "toTimeStamp": start + 7200,
        "seatLists": [{"seatName": "二等座", "seatPrice": 0, "ticketLeft": 99}]}]}}
    raw = CallToolResult(content=[{"type": "text", "text": "Train tickets: " + repr(payload)}])
    decoded = result_payload(raw, SimpleNamespace(name="searchTrainTickets", outputSchema=None))
    offers, invalid = parse_offers(decoded, ResponseContract.model_validate(TRAIN), direction="outbound",
        source="合成城市甲", target="合成城市乙", travel_date=date(2026, 11, 6), mode="train", request_id="synthetic", refresh_seconds=300)
    assert invalid == 0 and offers[0].price_per_person is None and not offers[0].price_complete
    assert offers[0].seats_available is None and offers[0].availability_status == "available"


def test_python_text_cannot_execute_code(tmp_path):
    """只允许字面量，前缀相同也不能执行任意函数或访问文件。"""
    raw = CallToolResult(content=[{"type": "text", "text": "Train tickets: __import__('pathlib').Path('should_not_exist').touch()"}])
    from app.errors import ToolError
    with pytest.raises(ToolError) as error:
        result_payload(raw, SimpleNamespace(name="searchTrainTickets", outputSchema=None))
    assert error.value.code == "mcp_result_format_unsupported"


@pytest.mark.parametrize("wrong_route", [False, True])
def test_observed_flight_profile_keeps_unknown_fees_and_checks_route(wrong_route):
    """复现实测航空字段，不把空税费当零，不把其他城市报价套给当前请求。"""
    from app.errors import ToolError
    start = int(datetime(2026, 11, 6, 8, tzinfo=ZoneInfo("Asia/Shanghai")).timestamp())
    payload = {"code": 200, "data": [{"flightno": "XX1001", "flightdepcode": "PEK", "flightarrcode": "SHA",
        "flightdeptimeplandate": start, "flightarrtimeplandate": start + 7200,
        "depcitycode": "CTU" if wrong_route else "BJS", "arrcitycode": "SHA", "stopflag": 0,
        "oilfee": "", "tax": "", "cabins": [{"classname": "合成舱位", "cabincode": "A", "price": 500, "seatnum": 10}]}]}
    def parse():
        """始终按生产内置映射解析，不给测试响应补税费或数量。"""
        return parse_offers(payload, ResponseContract.model_validate(FLIGHT), direction="outbound", source="北京", target="上海",
            travel_date=date(2026, 11, 6), mode="flight", request_id="synthetic", refresh_seconds=300,
            expected_origin_code="BJS", expected_destination_code="SHA")
    if wrong_route:
        with pytest.raises(ToolError) as error:
            parse()
        assert error.value.code == "mcp_response_contract_invalid"
    else:
        offers, invalid = parse()
        assert invalid == 0 and offers[0].currency == "CNY" and offers[0].price_per_person == 500
        assert not offers[0].price_complete and offers[0].tax_included is None
        assert offers[0].seats_available is None and offers[0].availability_status == "available"


@pytest.mark.parametrize("status,code", [(401, "mcp_auth_failed"), (403, "mcp_access_denied"), (429, "mcp_rate_limited")])
def test_http_rejections_are_classified_without_leaking_body(repo, status, code):
    """账户拒绝不是空班次，错误正文及 Key 不进入结果和事件。"""
    class Rejected(MCPServer):
        """在 HTTP 边界返回带合成敏感正文的失败。"""
        async def handle(self, req):
            """不读取实际服务或配置。"""
            return httpx.Response(status, text="synthetic-secret-response")
    result, runtime = invoke(repo, Rejected())
    assert not result.ok and result.error_code == code
    assert "synthetic-secret-response" not in str(repo.list_events(runtime.trip_id))


def test_external_schema_references_are_rejected_before_paid_calls(repo):
    """Schema 不能触发第二条未受控网络访问，包括 dynamicRef。"""
    server = MCPServer()
    server.tools[0]["inputSchema"] = {"$dynamicRef": "https://internal.invalid/private"}
    result, _ = invoke(repo, server)
    assert not result.ok and result.error_code == "mcp_schema_unsupported" and server.calls == []


def test_response_limit_is_enforced_during_streaming(repo):
    """真实 SDK 消费流时超过大小上限即失败，不能先无限分配正文再投影。"""
    server = MCPServer(failures={"getFlightPriceByCities": "x" * 8000})
    result, _ = invoke(repo, server, mcp_max_response_bytes=4096, tool_timeout_seconds=0.2)
    assert not result.ok
    assert result.error_code in {"mcp_response_too_large", "tool_timeout", "mcp_protocol_error"}


def test_v8_upgrade_backs_up_and_keeps_tool_metadata(tmp_path):
    """已有工具账本、运行和历史在 v9 升级中保留，备份使用既有 SQLite 一致快照机制。"""
    from app.storage.db import Database, Repository, SCHEMA_VERSION
    path = tmp_path / "old.sqlite"
    repo = Repository(Database(path))
    trip = repo.create_trip(Trip())
    repo.create_run("old_run", trip.id, "offline_demo", "v2")
    with repo.db.connect() as conn:
        conn.execute("DROP TABLE mcp_requests")
        conn.execute("PRAGMA user_version=8")
        conn.execute("INSERT INTO tool_executions VALUES ('old_call','old_run','research','demo','ok',1,2,10,1,NULL)")
    upgraded = Database(path)
    with upgraded.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT elapsed_ms FROM tool_executions WHERE call_id='old_call'").fetchone()[0] == 10
        assert conn.execute("SELECT COUNT(*) FROM mcp_requests").fetchone()[0] == 0
    assert list(tmp_path.glob(f"old.sqlite.pre-kb-v{SCHEMA_VERSION}.*.bak"))
