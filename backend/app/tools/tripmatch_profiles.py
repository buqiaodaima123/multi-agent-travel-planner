"""2026-10-28 官方端点实测的字段结构；价格完整性、未知权益保持保守，不使用模型猜测。"""

from copy import deepcopy
from urllib.parse import urlsplit


# 官方说明以 RMB 表达 seatPrice/current fare。实测未提供完整税费声明，因此不宣称全价。
# 铁路映射没有 price_complete/税费字段：有票面价时统一解析为 price_status="fare_only"，
# 可以进入估算规划，但不能被当作可按此价购买的全价报价。
# https://dataworks.variflight.com/blog/why-use-variflight-s-tripmatch-mcp-server-for-china-inbound-travel/
TRAIN = {
    "version": "tripmatch_remote_train_20261028", "amount_unit": "major", "price_basis": "adult",
    "datetime_encoding": "unix_seconds", "documented_currency": "CNY", "count_sentinels": [99], "zero_price_is_unknown": True,
    "response_schema": {"type": "object", "required": ["code", "data"], "properties": {
        "code": {"const": 200}, "data": {"type": "object", "required": ["code", "data"], "properties": {
            "code": {"const": 0}, "data": {"type": "array", "items": {"type": "object",
                "required": ["trainNumber", "fromStation", "toStation", "fromTimeStamp", "toTimeStamp", "seatLists"]}}}}}},
    "records_path": ["data", "data"], "variants_path": ["seatLists"],
    "fields": {"code": ["row", "trainNumber"], "from_station": ["row", "fromStation"],
        "to_station": ["row", "toStation"], "depart": ["row", "fromTimeStamp"], "arrive": ["row", "toTimeStamp"],
        "cabin": ["variant", "seatName"], "price": ["variant", "seatPrice"], "seats": ["variant", "ticketLeft"]},
}

FLIGHT = {
    "version": "tripmatch_remote_flight_20261028", "amount_unit": "major", "price_basis": "adult",
    "datetime_encoding": "unix_seconds", "documented_currency": "CNY", "count_sentinels": [10], "direct_only": True,
    "zero_price_is_unknown": True,
    "response_schema": {"type": "object", "required": ["code", "data"], "properties": {
        "code": {"const": 200}, "data": {"type": "array", "items": {"type": "object",
            "required": ["flightno", "flightdepcode", "flightarrcode", "flightdeptimeplandate", "flightarrtimeplandate",
                         "depcitycode", "arrcitycode", "stopflag", "cabins"]}}}},
    "records_path": ["data"], "variants_path": ["cabins"],
    "fields": {"code": ["row", "flightno"], "from_station": ["row", "flightdepcode"],
        "to_station": ["row", "flightarrcode"], "depart": ["row", "flightdeptimeplandate"],
        "arrive": ["row", "flightarrtimeplandate"], "cabin": ["variant", "classname"],
        "cabin_code": ["variant", "cabincode"], "price": ["variant", "price"], "seats": ["variant", "seatnum"],
        "stops": ["row", "stopflag"], "origin_city_code": ["row", "depcitycode"],
        "destination_city_code": ["row", "arrcitycode"]},
}


def contract_for(settings, name):
    """管理员显式配置优先；内置映射只作用于已实测的官方端点，代理服务需另行核对契约。"""
    configured = settings.tripmate_contracts.get(name)
    if configured is not None:
        return deepcopy(configured)
    url = urlsplit(settings.tripmate_mcp_url)
    if url.hostname == "ai.variflight.com" and url.path.rstrip("/") == "/servers/tripmatch/mcp":
        profile = {"searchTrainTickets": TRAIN, "getFlightPriceByCities": FLIGHT}.get(name)
        return deepcopy(profile) if profile else None
    return None
