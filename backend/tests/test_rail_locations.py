"""行政城市适配与真实 MCP 业务错误形态；协议请求使用本地替身。"""
from datetime import date
import json

import pytest

from app.config import Settings
from app.errors import ToolError
from app.tools.rail_locations import RailLocationResolver
from app.tools.transport_contracts import ResponseContract, parse_offers
from app.tools.tripmatch_profiles import TRAIN


class District:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def _request(self, path, args):
        self.calls.append((path, args))
        return {'districts': self.rows}


@pytest.mark.parametrize('name,code,level', [('吉林市','220200','city'), ('齐齐哈尔市','230200','city'),
                                          ('北京市','110000','province'), ('苏州市','320500','city'), ('延吉市','222401','district')])
def test_verified_city_alias_keeps_identity_and_caches(name, code, level):
    client = District([{'name':name,'adcode':code,'level':level}])
    resolver = RailLocationResolver(Settings(_env_file=None),client=client,cache={})
    canonical, info = resolver.resolve(name)
    assert canonical == name[:-1] and info['adcode'] == code and info['query'] == name
    assert resolver.resolve(name) == (canonical, info) and len(client.calls) == 1


@pytest.mark.parametrize('name', ['吉林', '齐齐哈尔', '吉林省', '朝阳区', '延吉市火车站'])
def test_other_location_levels_are_not_trimmed_or_replaced(name):
    client = District([])
    assert RailLocationResolver(Settings(_env_file=None),client=client,cache={}).resolve(name) == (name,None)
    assert not client.calls


@pytest.mark.parametrize('rows', [[], [{'name':'吉林省','level':'province','adcode':'220000'}],
    [{'name':'测试市','level':'street','adcode':'220201'}],
    [{'name':'测试市','level':'city','adcode':'220200'}, {'name':'测试市','level':'city','adcode':'230200'}]])
def test_unconfirmed_or_ambiguous_identity_does_not_choose_first(rows):
    resolver = RailLocationResolver(Settings(_env_file=None),client=District(rows),cache={})
    with pytest.raises(ToolError):
        resolver.resolve('测试市')


def test_supplier_parameter_error_is_not_reported_as_response_drift():
    with pytest.raises(ToolError) as exc:
        parse_offers({'code':200,'data':{'error_code':3,'error':'untrusted secret text'}},
            ResponseContract.model_validate(TRAIN),direction='outbound',source='吉林市',target='北京',
            travel_date=date(2026,11,6),mode='train',request_id='test',refresh_seconds=300)
    assert exc.value.code == 'mcp_supplier_input_rejected'
    assert 'untrusted' not in exc.value.message


@pytest.mark.parametrize('direction', ['outbound','return'])
def test_sdk_uses_canonical_names_without_mutating_bound_requirements(repo, monkeypatch, direction):
    from tests.test_mcp_transport import MCPServer, invoke, request
    from app.tools import tripmatch
    from copy import deepcopy
    req = request().model_copy(update={'origin_city':'吉林市','destination_city':'北京','allowed_modes':['flight','train']})
    before = req.model_dump()
    class NoAirport:
        def resolve(self, query):
            raise ToolError('aviation_location_not_found','未匹配到航空地点')
    monkeypatch.setattr(tripmatch, 'RailLocationResolver', lambda settings: RailLocationResolver(settings,
        client=District([{'name':'吉林市','adcode':'220200','level':'city'}]), cache={}))
    server = MCPServer()
    # 真实官方铁路响应形态，日期由生产 SDK 请求绑定；不存在外部网络请求。
    original = server.handle
    async def handle(request):
        import httpx
        from datetime import datetime
        from zoneinfo import ZoneInfo
        body = json.loads(request.content) if request.content else {}
        if body.get('method') == 'tools/call':
            args=body['params']['arguments']
            assert (args['from_city'],args['to_city']) == (('吉林','北京') if direction=='outbound' else ('北京','吉林'))
            stamp=int(datetime.fromisoformat(args['date']+'T08:00').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp())
            payload={'code':200,'data':{'code':0,'data':[{'trainNumber':'TEST1','fromStation':args['from_city'],
                'toStation':args['to_city'],'fromTimeStamp':stamp,'toTimeStamp':stamp+7200,
                'seatLists':[{'seatName':'二等座','seatPrice':100,'ticketLeft':9}]}]}}
            server.calls.append((body['params']['name'],args))
            return httpx.Response(200,json={'jsonrpc':'2.0','id':body['id'],'result':{'content':[{'type':'text','text':json.dumps(payload)}]}})
        return await original(request)
    server.handle=handle
    result, _ = invoke(repo,server,req=req,direction=direction,location_resolver=NoAirport(),
                       tripmate_contracts={'searchTrainTickets':deepcopy(TRAIN)})
    assert result.ok and len(result.data['offers']) == 1
    assert result.data['offers'][0]['from_city'] == ('吉林市' if direction=='outbound' else '北京')
    assert result.data['rail_location_lookups'][0]['supplier_name'] == '吉林'
    assert req.model_dump() == before and len(server.calls) == 1


def test_refresh_due_quote_can_be_used_for_planning_but_not_committed(repo):
    from datetime import timedelta
    from types import SimpleNamespace
    from app.domain.models import Trip, now_local
    from app.context.history import evidence_expired
    from app.tools.transport_service import TransportService
    from app.tools.transport_freshness import require_snapshot
    from app.errors import ConflictError
    from tests.test_transport_semantics import requirements, offer, AT
    req=requirements()
    service=TransportService(Settings(_env_file=None),None)
    leg=offer('outbound','T1',AT,AT+timedelta(hours=2),100,
        quote_provider='tripmatch',quote_price_basis='adult',refresh_after=now_local()-timedelta(seconds=1))
    option=service._build_option([leg],req,'outbound')
    ev=service._option_evidence(option,req,'outbound')
    assert ev.valid_until is None and not evidence_expired(ev)
    trip=repo.create_trip(Trip(requirements=req));ev.trip_id=trip.id;repo.save_evidence([ev])
    version=SimpleNamespace(days=[SimpleNamespace(items=[SimpleNamespace(evidence_ids=[ev.id])])])
    with repo.db.connect() as conn:
        with pytest.raises(ConflictError) as exc:
            require_snapshot(conn,trip.id,version)
    assert exc.value.code=='transport_quote_expired'
    # 供应商明确的有效期仍为硬失效，不因用于规划而延长。
    leg.supplier_valid_until=now_local()-timedelta(seconds=1)
    expired=service._option_evidence(service._build_option([leg],req,'outbound'),req,'outbound')
    assert evidence_expired(expired)
