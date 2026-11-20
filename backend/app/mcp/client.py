"""官方 SDK 的有限能力客户端；同一次业务查询复用连接，退出时关闭全部资源。"""

from contextlib import asynccontextmanager
from datetime import timedelta
from hashlib import sha256
import asyncio
import ast
import json
from time import perf_counter
from urllib.parse import urlsplit

import httpx
from jsonschema import validators
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.exceptions import McpError

from app.errors import ToolError
from app.tools.execution import remaining_timeout, check_execution


ALLOWED_TOOLS = frozenset({"getFlightPriceByCities", "searchTrainTickets", "searchTrainTicketsByCity"})


def validate_schema(schema):
    """只接受自包含 Schema，禁止远端 $ref 发起额外网络访问或借描述改变执行权限。"""
    def walk(value):
        """递归检查实际的 Schema 结构，不解释工具描述中的自然语言指令。"""
        if isinstance(value, dict):
            for ref in ("$ref", "$dynamicRef", "$recursiveRef"):
                if ref in value and not str(value[ref]).startswith("#/"):
                    raise ToolError("mcp_schema_unsupported", "工具 Schema 含不支持的外部引用")
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    try:
        walk(schema)
        validator = validators.validator_for(schema)
        validator.check_schema(schema)
        return validator(schema)
    except ToolError:
        raise
    except Exception:
        raise ToolError("mcp_schema_invalid", "工具 Schema 不合法") from None


def validate_value(schema, value, code):
    """验证服务端/本地契约；错误只返回分类，绝不回显包含参数或报价的校验异常。"""
    try:
        validate_schema(schema).validate(value)
    except ToolError:
        raise
    except Exception:
        raise ToolError(code, "工具数据不符合已验证契约") from None


def result_payload(result, tool):
    """解包 MCP 结果，兼容明确的 JSON 文本；文本错误不能被解释成空列表。"""
    blocks = result.content
    texts = [block.text for block in blocks if block.type == "text"]
    if result.isError or any(text.lstrip().startswith(("Error executing tool", "Error:")) for text in texts):
        message=' '.join(texts).lower()
        if any(token in message for token in ('余额不足','insufficient balance','insufficient credits','insufficient_balance')):
            # 只分类已明确失败的返回；不将供应商正文、URL 或凭证带入日志和用户提示。
            raise ToolError('mcp_supplier_insufficient_balance','交通供应商账户余额不足，无法查询或刷新报价')
        raise ToolError("mcp_tool_execution_failed", "供应商报告工具执行失败")
    structured = getattr(result, "structuredContent", None)
    if structured is not None:
        if tool.outputSchema:
            validate_value(tool.outputSchema, structured, "mcp_output_contract_invalid")
        return structured
    if not blocks or len(blocks) != len(texts):
        raise ToolError("mcp_result_format_unsupported", "工具结果缺少唯一可校验的 JSON 数据")
    try:
        # MCP 可将列表序列化为多个独立 TextContent；逐个解析并保留完整单元，不拼接 JSON 字符串。
        def decode(text):
            """只兼容已实测的供应商文本前缀；literal_eval 仅解析字面量，不执行调用或表达式。"""
            prefixes = {"searchTrainTickets": "Train tickets: ", "getFlightPriceByCities": "Flight prices: "}
            prefix = prefixes.get(tool.name)
            if prefix and text.startswith(prefix):
                body = text[len(prefix):]
                try:
                    return json.loads(body)
                except ValueError:
                    return ast.literal_eval(body)
            return json.loads(text)
        values = [decode(text) for text in texts]
        return values[0] if len(values) == 1 else values
    except (ValueError, TypeError, SyntaxError, RecursionError, MemoryError):
        raise ToolError("mcp_result_format_unsupported", "工具返回非 JSON 内容") from None


class LimitedStream(httpx.AsyncByteStream):
    """读取时限制响应总字节，JSON/SSE 都在分配完整大正文前受限。"""

    def __init__(self, stream, limit):
        """保留底层关闭语义，避免超限异常后连接仍被占用。"""
        self.stream, self.limit = stream, limit

    async def __aiter__(self):
        """每个块检查父级截止时间，防止流式响应无限占用工具窗口。"""
        count = 0
        async for chunk in self.stream:
            check_execution()
            count += len(chunk)
            if count > self.limit:
                raise ToolError("mcp_response_too_large", "工具响应超过允许大小")
            yield chunk

    async def aclose(self):
        """关闭原始流；无后台继续解析或写入任务。"""
        await self.stream.aclose()


class MCPConnection:
    """单操作内持有 SDK 会话和能力清单；不把会话跨事件循环或凭证全局共享。"""

    def __init__(self, session, settings, audit):
        """注入可信预算记录器；真实业务请求统一受父调用与外部次数限制。"""
        self.session, self.settings, self.audit = session, settings, audit
        self.tools = {}
        self.protocol_version = None
        self.last_request_id = None

    async def _request(self, name, operation, *, business=False, process=None):
        """每次工具请求独立预留额度，无重试；网络超时也保留可能已计费的预留。"""
        check_execution()
        identity = self.audit.start(name, business=business)
        self.last_request_id = identity
        started, status, error_code = perf_counter(), "failed", None
        try:
            timeout = remaining_timeout(self.settings.transport_tool_timeout_seconds)
            from app.workflow.telemetry import external_call
            with external_call("transport_mcp", name, credits=self.settings.transport_call_cost_credits if business else None):
                result = await asyncio.wait_for(operation(), timeout=timeout)
                check_execution()
                if process:
                    result = process(result)
                    check_execution()
            self.audit.finish(identity, "ok")
            status = "ok"
            return result
        except BaseException as exc:
            error_code = getattr(exc, "code", "mcp_request_failed")
            self.audit.finish(identity, "failed", error_code)
            raise
        finally:
            timing = getattr(self.audit, "timing", None)
            if callable(timing):
                timing(identity, name, business=business, status=status, error_code=error_code,
                       elapsed_ms=max(0, int((perf_counter()-started)*1000)))

    async def discover(self):
        """初始化并有界分页发现，工具描述仅作数据；只保存允许清单中的能力。"""
        initialized = await self._request("initialize", self.session.initialize)
        self.protocol_version = initialized.protocolVersion
        cursor, seen = None, set()
        for _ in range(self.settings.mcp_max_tool_pages):
            page = await self._request("tools/list", lambda: self.session.list_tools(cursor=cursor))
            for tool in page.tools:
                if tool.name in ALLOWED_TOOLS:
                    if tool.name in self.tools:
                        raise ToolError("mcp_duplicate_tool", "能力清单包含重复工具")
                    validate_schema(tool.inputSchema)
                    if tool.outputSchema:
                        validate_schema(tool.outputSchema)
                    self.tools[tool.name] = tool
            cursor = page.nextCursor
            if cursor is None:
                return
            if cursor in seen:
                raise ToolError("mcp_discovery_pagination_invalid", "能力发现分页游标重复")
            seen.add(cursor)
        raise ToolError("mcp_discovery_limit", "能力发现超过分页上限")

    async def call(self, name, arguments):
        """调用已发现并允许的工具，输入 Schema 不匹配时不产生付费请求。"""
        tool = self.tools.get(name)
        if name not in ALLOWED_TOOLS or tool is None:
            raise ToolError("mcp_tool_missing", "供应商未提供允许的交通查询能力")
        validate_value(tool.inputSchema, arguments, "mcp_input_contract_invalid")
        def decode(result):
            """可选验收观察器先接收原始对象，业务仍只得到校验后的值，不把正文写入账本。"""
            observer = getattr(self, "raw_observer", None)
            if observer:
                observer(name, result)
            return result_payload(result, tool)
        try:
            result = await self._request(name, lambda: self.session.call_tool(name, arguments,
                read_timeout_seconds=timedelta(seconds=remaining_timeout(self.settings.transport_tool_timeout_seconds))), business=True, process=decode)
        except McpError as exc:
            code = {-32602: "mcp_input_contract_invalid", -32601: "mcp_tool_missing"}.get(exc.error.code, "mcp_tool_protocol_error")
            raise ToolError(code, "远端交通工具未按协议完成") from None
        return result


@asynccontextmanager
async def connect(settings, audit, *, transport=None):
    """使用 API Key 请求头及官方 SDK；客户端仅连接管理员明确配置的 HTTPS 端点。"""
    url = urlsplit(settings.tripmate_mcp_url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.fragment:
        raise ToolError("mcp_configuration_invalid", "MCP 地址必须为不含用户凭证的 HTTPS 端点")
    # 禁止 URL 携带密钥，避免异常/历史/代理日志泄漏；只允许公开的 compact 配置。
    if url.query not in {"", "profile=compact"}:
        raise ToolError("mcp_configuration_invalid", "MCP 地址包含未允许的查询参数")
    if not settings.tripmate_mcp_token.strip():
        raise ToolError("mcp_auth_not_configured", "未配置 Tripmatch API Key")
    async def limit_response(response):
        """响应钩子不读取内容；让 SDK 消费限额内的 JSON 或 SSE 流。"""
        length = response.headers.get("content-length", "")
        if ((length.isdigit() and int(length) > settings.mcp_max_response_bytes) or
                (response.is_stream_consumed and len(response.content) > settings.mcp_max_response_bytes)):
            raise ToolError("mcp_response_too_large", "工具响应超过允许大小")
        response.stream = LimitedStream(response.stream, settings.mcp_max_response_bytes)
    def classify(error):
        """SDK 任务组可多层包装；只提取稳定分类，不记录异常正文。"""
        if isinstance(error, ToolError):
            return error
        if isinstance(error, (asyncio.TimeoutError, httpx.TimeoutException)):
            return ToolError("mcp_timeout", "MCP 服务请求超时")
        if isinstance(error, httpx.HTTPStatusError):
            status = error.response.status_code
            code = {401: "mcp_auth_failed", 403: "mcp_access_denied", 429: "mcp_rate_limited"}.get(status, "mcp_http_error")
            return ToolError(code, "MCP 服务拒绝或未完成请求")
        if isinstance(error, httpx.TransportError):
            return ToolError('mcp_connection_failed', '交通服务连接中断，尚未取得可用结果')
        for child in getattr(error, "exceptions", []):
            found = classify(child)
            if found:
                return found
        return None

    # Retry only setup, before control is yielded to a possibly paid operation.
    # Every attempt creates/closes its own SDK session in this event loop.
    for attempt in range(2):
        ready = False
        try:
            check_execution()
            async with httpx.AsyncClient(headers={"X-API-Key": settings.tripmate_mcp_token.strip()},
                    timeout=remaining_timeout(settings.transport_tool_timeout_seconds), trust_env=False,
                    follow_redirects=False, transport=transport, event_hooks={"response": [limit_response]}) as client:
                async with streamable_http_client(settings.tripmate_mcp_url, http_client=client) as (read, write, _):
                    async with ClientSession(read, write) as session:
                        connection = MCPConnection(session, settings, audit)
                        await asyncio.wait_for(connection.discover(),
                            timeout=remaining_timeout(settings.mcp_setup_timeout_seconds))
                        check_execution()
                        ready = True
                        yield connection
                        return
        except BaseException as exc:
            if isinstance(exc, asyncio.CancelledError):
                raise
            error = classify(exc) or ToolError("mcp_protocol_error", "MCP 协议或连接未完成")
            check_execution()
            if (not ready and attempt == 0 and error.code in {"mcp_timeout", "mcp_connection_failed"}
                    and remaining_timeout(settings.transport_tool_timeout_seconds) > settings.mcp_setup_timeout_seconds + 6):
                continue
            if not ready and error.code == "mcp_timeout":
                error = ToolError('mcp_setup_timeout', '交通服务握手或能力发现超时，业务报价查询尚未发出')
            raise error from None
