"""可配置报价网关。没有配置时显式失败，绝不从 POI 消费字段推算酒店价格。"""
import json
from urllib.parse import urlsplit

import httpx
from pydantic import TypeAdapter, ValidationError

from app.domain.hotel_quotes import stay_binding
from app.domain.models import HotelQuote
from app.errors import ToolError
from app.tools.execution import remaining_timeout


def hotel_quote_tool(settings, req, outbound, inbound, trip_id):
    from langchain_core.tools import tool
    from app.tools.adapters import EmptyInput
    from app.tools.registry import bind_tool
    @tool('search_hotel_quotes', args_schema=EmptyInput)
    def query():
        """查询服务端绑定日期、人数、间数和消费标准的酒店报价，不接受模型覆盖条件。"""
        return [q.model_dump(mode='json') for q in search_hotel_quotes(settings, req, outbound, inbound)]
    return bind_tool(query, trip_id)


def search_hotel_quotes(settings, req, outbound, inbound):
    if settings.hotel_quotes_provider == 'flyai':
        from app.tools.flyai import search_hotels
        return TypeAdapter(list[HotelQuote]).validate_python(search_hotels(settings, req, outbound, inbound)['quotes'])
    url = settings.hotel_quotes_url
    if not url:
        raise ToolError('hotel_quote_provider_unavailable', '未配置酒店实时报价服务')
    parts = urlsplit(url)
    if parts.scheme not in {'http', 'https'} or not parts.hostname or parts.username or parts.password or parts.query:
        raise ToolError('hotel_quote_configuration_invalid', '酒店报价地址必须是无凭据和查询参数的 HTTP(S) 地址')
    payload = stay_binding(req, outbound, inbound)
    payload['travelers'] = payload['travelers'].model_dump(mode='json')
    payload = json.loads(json.dumps(payload, default=lambda x: x.isoformat() if hasattr(x, 'isoformat') else x))
    headers = {}
    key = settings.hotel_quotes_api_key.get_secret_value()
    if key:
        headers['Authorization'] = 'Bearer ' + key
    from app.workflow.telemetry import external_call
    try:
        with external_call("hotel_gateway", "search"):
            with httpx.Client(timeout=remaining_timeout(settings.tool_timeout_seconds), follow_redirects=False) as client:
                with client.stream('POST', url, json=payload, headers=headers) as response:
                    response.raise_for_status()
                    content = bytearray()
                    for chunk in response.iter_bytes():
                        content.extend(chunk)
                        if len(content) > 262144:
                            raise ToolError('hotel_quote_response_too_large', '酒店报价结果超出大小限制')
            raw = json.loads(content)
            if not isinstance(raw, dict) or not isinstance(raw.get('quotes'), list) or len(raw['quotes']) > 20:
                raise ToolError('hotel_quote_contract_invalid', '酒店报价响应不符合约定')
            return TypeAdapter(list[HotelQuote]).validate_python(raw['quotes'])
    except (httpx.HTTPError, ValueError, ValidationError) as exc:
        raise ToolError('hotel_quote_query_failed', '酒店报价请求失败或响应不合法') from exc
