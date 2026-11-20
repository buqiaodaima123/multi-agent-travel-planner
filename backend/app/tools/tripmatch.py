"""Tripmatch 直达报价提供者：按已发现 Schema 选参数，按显式配置解析供应商记录。"""

import asyncio

from pydantic import ValidationError

from app.domain.models import TransportQueryResult
from app.errors import ToolError
from app.mcp.client import connect
from app.tools.execution import RemoteAudit, check_execution, remaining_timeout
from app.tools.transport_contracts import ResponseContract, parse_offers
from app.tools.tripmatch_profiles import contract_for
from app.tools.aviation_locations import AviationLocationResolver, flight_location
from app.tools.rail_locations import RailLocationResolver


def flight_code(name, settings, resolver=None):
    """兼容调用入口，编码来自动态查询或显式部署覆盖。"""
    return flight_location(name,settings,resolver).city_code


def select_request(connection, mode, req, direction, settings, locations=None):
    """只支持已核对的参数形态；新旧铁路命名显式兼容，不把站级查询冒充全城查询。"""
    source, target = ((req.origin_city, req.destination_city) if direction == "outbound" else (req.destination_city, req.origin_city))
    day = req.start_date if direction == "outbound" else req.end_date
    if day is None:
        raise ToolError("transport_date_required", "交通查询缺少日期")
    if mode == "flight":
        codes = [location.city_code for location in locations] if locations else [flight_code(source,settings),flight_code(target,settings)]
        return "getFlightPriceByCities", {"dep_city": codes[0],"arr_city": codes[1], "dep_date": day.isoformat()}
    name = "searchTrainTicketsByCity" if "searchTrainTicketsByCity" in connection.tools else "searchTrainTickets"
    tool = connection.tools.get(name)
    if tool is None:
        raise ToolError("mcp_tool_missing", "服务未提供城市级铁路查询")
    fields = set(tool.inputSchema.get("properties", {}))
    if {"from_city", "to_city", "date"} <= fields:
        return name, {"from_city": source, "to_city": target, "date": day.isoformat()}
    if {"from", "to", "date"} <= fields:
        return name, {"from": source, "to": target, "date": day.isoformat()}
    raise ToolError("mcp_input_contract_invalid", "城市级铁路参数 Schema 与已支持契约不符")


class MCPTransportProvider:
    """每次业务操作使用一个 SDK 连接完成发现和各渠道查询；无全局用户会话或隐式付费重试。"""

    mode = "mcp"
    fixture = False

    def __init__(self, settings, *, transport=None, location_resolver=None, rail_resolver=None):
        """固定配置快照；测试可注入 HTTP 协议替身，不改变正式业务解析逻辑。"""
        self.settings, self.transport = settings.model_copy(deep=True), transport
        self.location_resolver = location_resolver or AviationLocationResolver()
        self.rail_resolver = rail_resolver or RailLocationResolver(self.settings)

    def search(self, direction, req):
        """同步图节点只在自身线程运行事件循环，所有 SDK 资源在同一循环内创建和关闭。"""
        if not self.settings.tripmate_mcp_url:
            raise ToolError("transport_mcp_not_configured", "未配置 Tripmatch 服务地址")
        return asyncio.run(self.asearch(direction, req))

    async def asearch(self, direction, req):
        """各交通渠道独立失败；不丢弃另一渠道已通过类型校验的结果。"""
        result = TransportQueryResult()
        source, target = ((req.origin_city, req.destination_city) if direction == "outbound" else (req.destination_city, req.origin_city))
        day = req.start_date if direction == "outbound" else req.end_date
        succeeded = 0
        try:
            async with connect(self.settings, RemoteAudit(self.settings), transport=self.transport) as connection:
                for mode in dict.fromkeys(req.allowed_modes):
                    if mode not in {"flight", "train"}:
                        result.failures.append({"mode": mode, "code": "transport_mode_unsupported", "message": "当前供应商未接入该交通方式"})
                        continue
                    try:
                        check_execution()
                        locations = None
                        if mode=="flight":
                            locations=[]
                            for role,query in (("departure",source),("arrival",target)):
                                location = flight_location(query,self.settings,self.location_resolver)
                                locations.append(location)
                                result.location_lookups.append({"role":role,**location.model_dump()})
                        name, arguments = select_request(connection, mode, req, direction, self.settings, locations)
                        raw_contract = contract_for(self.settings, name)
                        if raw_contract is None:
                            raise ToolError("mcp_response_contract_required", "缺少已经核对的交通响应字段映射")
                        contract = ResponseContract.model_validate(raw_contract)
                        if mode == 'train' and contract.version.startswith('tripmatch_remote_train_'):
                            query_req = req.model_copy(deep=True)
                            for field in ('origin_city', 'destination_city'):
                                canonical, lookup = self.rail_resolver.resolve(getattr(req, field))
                                setattr(query_req, field, canonical)
                                if lookup:
                                    result.rail_location_lookups.append(lookup)
                            name, arguments = select_request(connection, mode, query_req, direction, self.settings)
                        payload = await connection.call(name, arguments)
                        offers, invalid = parse_offers(payload, contract, direction=direction, source=source,
                            target=target, travel_date=day, mode=mode, request_id=connection.last_request_id,
                            refresh_seconds=self.settings.transport_refresh_seconds,
                            max_records=self.settings.transport_max_source_records,
                            expected_origin_code=arguments.get("dep_city") if "origin_city_code" in contract.fields else None,
                            expected_destination_code=arguments.get("arr_city") if "destination_city_code" in contract.fields else None)
                        if locations:
                            departure,arrival=locations
                            offers=[o for o in offers if
                                (departure.kind!="airport" or o.from_station==departure.code) and
                                (arrival.kind!="airport" or o.to_station==arrival.code)]
                        result.offers.extend(offers)
                        succeeded += 1
                        if invalid:
                            result.failures.append({"mode": mode, "code": "mcp_partial_record_failure",
                                "message": f"{invalid} 条报价记录契约不完整，未作为候选"})
                    except (ToolError, ValidationError) as exc:
                        code = exc.code if isinstance(exc, ToolError) else "mcp_contract_configuration_invalid"
                        # 超时/取消没有可用结果，必须向上抛出，不能包装成"该渠道失败"的普通数据。
                        if code in {"tool_cancelled", "tool_timeout", "mcp_timeout"}:
                            raise
                        message = exc.message if isinstance(exc,ToolError) and code.startswith(("aviation_location_", "rail_location_", "mcp_supplier_")) else "该交通渠道未完成可信报价查询"
                        result.failures.append({"mode": mode, "code": code, "message": message})
                        if code=='mcp_supplier_insufficient_balance':
                            break  # 同一账户的余额故障不通过其他交通方式继续消耗请求。
        except ToolError as exc:
            if exc.code in {"tool_cancelled", "tool_timeout", "mcp_timeout"}:
                raise
            result.failures.append({"mode": "all", "code": exc.code, "message": "交通服务连接或协议处理未完成"})
        if any(not offer.price_complete for offer in result.offers):
            result.warnings.append("quote_price_incomplete")
        if any(offer.seats_available is None for offer in result.offers):
            result.warnings.append("quote_exact_availability_unknown")
        result.status = ("partial" if succeeded else "failed") if result.failures else "partial" if result.warnings else "ok" if result.offers else "empty"
        return result
