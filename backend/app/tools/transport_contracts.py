"""显式交通响应映射；没有核实的供应商字段契约就拒绝解析，不猜字段或补造余票。"""

from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from typing import Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.models import TransportOffer, FactType, now_local
from app.errors import ToolError
from app.mcp.client import validate_value, validate_schema


class ResponseContract(BaseModel):
    """仅从服务端配置读取。fields 以 row/variant 为根，日期/税费/余票不得由模型赋值。"""

    model_config = ConfigDict(extra="forbid")
    version: str = Field(min_length=1, max_length=80)
    response_schema: dict
    records_path: list[str] = Field(default_factory=list)
    variants_path: list[str] | None = None
    fields: dict[str, list[str]]
    timezone: Literal["Asia/Shanghai"] = "Asia/Shanghai"
    amount_unit: Literal["major", "minor"]
    datetime_encoding: Literal["iso", "unix_seconds"] = "iso"
    documented_currency: Literal["CNY"] | None = None
    count_sentinels: list[int] = Field(default_factory=list)
    direct_only: bool = False
    zero_price_is_unknown: bool = False
    price_basis: Literal["adult", "unknown"] = "unknown"
    # 非数字余票值必须有已核对的语义表，例如“有”只表示可用状态，不产生虚构数量。
    availability_values: dict[str, Literal["available", "sold_out", "unknown"]] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_contract(self):
        """只允许已实现的业务字段；明确要求班次、实际站点、席别与完整日期时间。"""
        allowed = {"code", "from_station", "to_station", "depart", "arrive", "cabin", "price",
                   "currency", "tax_included", "price_complete", "seats", "availability", "quote_id", "valid_until",
                   "refundable", "baggage_included", "through_ticket", "stops", "cabin_code",
                   "origin_city_code", "destination_city_code"}
        required = {"code", "from_station", "to_station", "depart", "arrive", "cabin"}
        if not required <= set(self.fields) or set(self.fields) - allowed:
            raise ValueError("交通响应字段映射缺少必要字段或包含未知字段")
        if any(not path or path[0] not in {"row", "variant"} for path in self.fields.values()):
            raise ValueError("字段路径必须显式以 row 或 variant 开始")
        validate_schema(self.response_schema)
        return self

    def fingerprint(self):
        """契约版本和全部映射共同标识语义，修改配置后旧报价不能继续当作当前契约结果。"""
        return sha256(json.dumps(self.model_dump(), sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def at_path(value, path):
    """只按精确字段路径读取；不存在保持未知，绝不扫描相似字段名寻找替代值。"""
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def local_datetime(value, zone, encoding="iso"):
    """要求完整日期时间；不能把仅有时分的到达时间猜成当日或次日。"""
    if encoding == "unix_seconds":
        if type(value) is not int:
            raise ValueError("时间戳必须为整数秒")
        return datetime.fromtimestamp(value, ZoneInfo(zone)).replace(tzinfo=None)
    if not isinstance(value, str) or len(value) < 16:
        raise ValueError("缺少完整日期时间")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo:
        parsed = parsed.astimezone(ZoneInfo(zone)).replace(tzinfo=None)
    return parsed


def amount(value, unit):
    """用十进制验证人民币精度，拒绝负数、NaN、布尔和无法解释的附带文本。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise ValueError("价格类型错误")
    number = Decimal(str(value)) / (100 if unit == "minor" else 1)
    if not number.is_finite() or number < 0 or number != number.quantize(Decimal("0.01")):
        raise ValueError("价格精度或数值错误")
    return float(number)


def parse_offers(payload, contract, *, direction, source, target, travel_date, mode, request_id,
                 refresh_seconds, max_records=1000, expected_origin_code=None, expected_destination_code=None):
    """验证整份响应后逐条解析；局部坏记录显式计数，整份不可识别与空结果严格区分。"""
    # 官方响应可能在 HTTP/外层 code=200 内返回业务失败；这不是报价字段漂移。
    if contract.version.startswith('tripmatch_remote_') and isinstance(payload, dict) and payload.get('code') == 200:
        data = payload.get('data')
        if isinstance(data, dict) and data.get('error_code') not in (None, 0, '0'):
            code = 'mcp_supplier_input_rejected' if data.get('error_code') in (3, '3') else 'mcp_supplier_query_failed'
            message = ('交通供应商未接受查询参数，请核对城市与站点名称适配；无需因此更改预算或日期'
                       if code == 'mcp_supplier_input_rejected' else '交通供应商返回业务查询失败，尚未取得有效报价')
            raise ToolError(code, message)
    validate_value(contract.response_schema, payload, "mcp_response_contract_invalid")
    records = at_path(payload, contract.records_path)
    if not isinstance(records, list):
        raise ToolError("mcp_response_contract_invalid", "报价记录路径不是列表")
    if len(records) > max_records:
        raise ToolError("mcp_result_limit", "报价记录超过解析上限，请收窄查询")
    offers, invalid, expanded = [], 0, 0
    for row in records:
        variants = at_path(row, contract.variants_path) if contract.variants_path is not None else [None]
        if not isinstance(variants, list):
            invalid += 1
            continue
        for variant in variants:
            expanded += 1
            if expanded > max_records:
                raise ToolError("mcp_result_limit", "席别记录超过解析上限")
            values = {name: at_path({"row": row, "variant": variant}, path) for name, path in contract.fields.items()}
            try:
                if contract.direct_only:
                    if type(values.get("stops")) is not int or values["stops"] < 0:
                        raise ValueError("经停字段不符合契约")
                    if values["stops"] != 0:
                        # 当前只消费直达契约；经停航班不可因同一班次号被错误当作无经停。
                        continue
                if expected_origin_code and values.get("origin_city_code") != expected_origin_code:
                    raise ValueError("航空出发城市与请求不符")
                if expected_destination_code and values.get("destination_city_code") != expected_destination_code:
                    raise ValueError("航空到达城市与请求不符")
                if any(not isinstance(values[name], str) or not values[name].strip()
                       for name in ("code", "from_station", "to_station", "cabin")):
                    raise ValueError("班次身份不完整")
                depart = local_datetime(values["depart"], contract.timezone, contract.datetime_encoding)
                arrive = local_datetime(values["arrive"], contract.timezone, contract.datetime_encoding)
                if depart.date() != travel_date:
                    raise ValueError("查询日期与返回班次不符")
                price = amount(values.get("price"), contract.amount_unit)
                if contract.zero_price_is_unknown and price == 0:
                    price = None
                currency = values.get("currency") or contract.documented_currency or "UNKNOWN"
                # 税费/完整性必须是源数据明确的布尔；缺失保持未知而不是默认全价。
                tax = values.get("tax_included") if type(values.get("tax_included")) is bool else None
                complete = values.get("price_complete") is True and currency == "CNY" and price is not None
                if mode == "flight":
                    complete = complete and tax is True
                raw_seats = values.get("seats")
                seats = raw_seats if type(raw_seats) is int and raw_seats >= 0 else None
                state = "available" if seats and seats > 0 else "sold_out" if seats == 0 else contract.availability_values.get(str(values.get("availability")), "unknown")
                if seats in contract.count_sentinels:
                    # 上游常用上限值不能宣称是精确数量，仍可保留“有票”的原始可用状态。
                    seats = None
                queried = now_local()
                supplier_expiry = local_datetime(values["valid_until"], contract.timezone) if values.get("valid_until") else None
                if supplier_expiry and supplier_expiry <= queried:
                    raise ValueError("供应商报价已过期")
                identity = sha256(json.dumps([request_id, values, contract.fingerprint()], sort_keys=True, ensure_ascii=False).encode()).hexdigest()[:24]
                offers.append(TransportOffer(id="off_" + identity, direction=direction, mode=mode,
                    code=values["code"], from_city=source, to_city=target, from_station=values["from_station"],
                    to_station=values["to_station"], cabin=(values["cabin"] + " [" + str(values["cabin_code"]) + "]")
                    if values.get("cabin_code") is not None else values["cabin"], depart=depart, arrive=arrive,
                    price_per_person=price, currency=currency, price_complete=complete, tax_included=tax,
                    seats_available=seats, availability_status=state,
                    refundable=values.get("refundable") if type(values.get("refundable")) is bool else None,
                    baggage_included=values.get("baggage_included") if type(values.get("baggage_included")) is bool else None,
                    through_ticket=values.get("through_ticket") is True,
                    source_name="Tripmatch MCP", source_url="https://ai.variflight.com/zh/docs/tripmatch",
                    fact_type=FactType.TOOL_FACT, retrieved_at=queried, quote_provider="tripmatch",
                    supplier_quote_id=str(values["quote_id"]) if values.get("quote_id") is not None else None,
                    quote_request_id=request_id, quote_contract=contract.fingerprint(), quote_price_basis=contract.price_basis,
                    refresh_after=queried + timedelta(seconds=refresh_seconds), supplier_valid_until=supplier_expiry,
                    timezone=contract.timezone))
            except (ValueError, TypeError, InvalidOperation, OverflowError, OSError):
                invalid += 1
    if records and not offers and invalid:
        raise ToolError("mcp_response_contract_invalid", "返回记录无法按当前契约解析")
    return offers, invalid
