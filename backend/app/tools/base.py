"""工具运行时：统一超时、异常、证据记录和事件日志。

任何工具失败都会返回 ok=False 并写明错误码；上层不得把它改写为成功，
也不得用模型补造缺失的票价、天气或开放规则。
"""

from __future__ import annotations

import time
import logging
from pathlib import Path
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Literal

from pydantic import ValidationError
from app.auth import current_actor
from app.memory.scope import current_owner
from app.errors import AppError, NotFoundError
from app.config import Settings
from app.tools.execution import ToolLedger, execution_scope
from app.tools.registry import TOOL_POLICIES, BoundTool

from app.domain.models import FactType, RunEvent, now_local
from app.domain.models import new_id
from app.context.history import InteractionHistory
from app.errors import ToolError
from app.storage.db import Repository

SENSITIVE_KEYS = {
    "api_key",
    "apikey",
    "authorization",
    "token",
    "access_token",
    "secret",
    "password",
    "key",
}


def sanitize(value: Any, *, depth: int = 0) -> Any:
    if depth > 4:
        return "…"
    if isinstance(value, dict):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if str(key).lower() in SENSITIVE_KEYS:
                result[key] = "***"
            else:
                result[key] = sanitize(item, depth=depth + 1)
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize(item, depth=depth + 1) for item in list(value)[:20]]
    if isinstance(value, str) and len(value) > 800:
        return value[:800] + "…"
    return value


@dataclass
class ToolResult:
    ok: bool
    data: Any = None
    source_name: str = ""
    source_url: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    latency_ms: int = 0
    queried_at: datetime = field(default_factory=now_local)
    fact_type: FactType = FactType.TOOL_FACT
    call_id: str | None = None
    status: Literal["ok", "empty", "partial", "failed", "cancelled"] = "ok"
    attempts: int = 0


class RunContext:
    """一次图运行的事件与计数上下文。"""

    def __init__(self, repo: Repository, trip_id: str, run_id: str, mode: str = "real", *, settings: Settings | None = None) -> None:
        self.repo = repo
        self.trip_id = trip_id
        self.run_id = run_id
        self.mode = mode
        # 默认构造仅用于本地兼容入口；业务工厂显式传配置，绝不在这里读取 .env。
        self.settings = settings or Settings(_env_file=None)
        self.actor, self.memory_owner = current_actor(), current_owner()
        self.ledger = ToolLedger(self)

    def event(
        self,
        agent: str,
        event_type: str,
        summary: str,
        *,
        status: str = "ok",
        payload: dict[str, Any] | None = None,
        duration_ms: int | None = None,
    ) -> RunEvent:
        event = RunEvent(
            run_id=self.run_id,
            trip_id=self.trip_id,
            agent=agent,
            event_type=event_type,
            status=status,
            summary=summary,
            payload=sanitize(payload or {}),
            duration_ms=duration_ms,
        )
        return self.repo.add_event(event)

    def _authorize(self):
        """绑定身份不随调用方切换；运行 ID 还必须真实属于同一旅行。"""
        if current_actor() != self.actor or current_owner() != self.memory_owner:
            raise NotFoundError("运行不存在或无权访问")
        self.repo.require_trip(self.trip_id)
        run = self.repo.get_run(self.run_id)
        if not run or run["trip_id"] != self.trip_id:
            raise NotFoundError("运行不存在或不属于本次旅行")

    def cancel_tool(self, call_id):
        """服务端取消入口只操作本运行的租约，不对模型开放取消其他任务的能力。"""
        self._authorize()
        return self.ledger.cancel(call_id)

    def invoke_tool(self, agent, bound_tool, arguments, *, fact_type=FactType.TOOL_FACT):
        """执行服务端创建的 @tool；角色、Schema 和输出类型均在真正调用业务前后检查。"""
        name = bound_tool.name
        policy = TOOL_POLICIES.get(name)
        parsed = None
        def validate():
            """预校验在预算预留前完成；未知字段、错旅行不会触发真实工具或消耗次数。"""
            nonlocal parsed
            if not policy:
                raise ToolError("tool_not_registered", "该工具未注册")
            if not isinstance(bound_tool, BoundTool) or (bound_tool.trip_id, bound_tool.actor, bound_tool.memory_owner) != (self.trip_id, self.actor, self.memory_owner):
                raise ToolError("tool_binding_mismatch", "工具绑定的身份或旅行与当前运行不一致")
            if agent not in policy.roles:
                raise ToolError("tool_role_forbidden", "当前角色不能调用该工具")
            schema = bound_tool.args_schema
            if not isinstance(arguments, dict) or not schema:
                raise ToolError("tool_invalid_arguments", "工具参数必须符合注册的对象 Schema")
            # 工具模型统一 extra=forbid；这里再检查一次，兼容旧的自动推导 Schema。
            if set(arguments) - set(schema.model_fields):
                raise ToolError("tool_invalid_arguments", "工具参数包含未允许的字段")
            parsed = schema.model_validate(arguments)
        def execute():
            """仅把经验证的参数交给服务端工厂工具；不记录原始参数正文。"""
            return bound_tool.invoke(parsed.model_dump())
        return self._execute(agent, name, execute, source_name=policy.source if policy else "",
                             fact_type=fact_type, policy=policy, preflight=validate)

    def tool_call(self, agent: str, tool_name: str, func: Callable[[], Any], *, source_name="",
                  fact_type=FactType.TOOL_FACT, summary=None) -> ToolResult:
        """兼容可信 Python 回调；不向模型暴露，业务适配改用 invoke_tool 的注册 Schema 边界。"""
        return self._execute(agent, tool_name, func, source_name=source_name, fact_type=fact_type,
                             policy=TOOL_POLICIES.get(tool_name))

    def _execute(self, agent, tool_name, func, *, source_name, fact_type, policy, preflight=None):
        """一次逻辑调用只记录一对历史；重试单独计次数，日志仅保存状态与计数。"""
        from app.agents.catalog import AGENTS
        from app.workflow.task_lease import record_effect
        from app.workflow.telemetry import event as trace_event
        self._authorize()
        call_id, started = new_id("tool_call"), time.perf_counter()
        history = InteractionHistory(self.repo)
        history.tool(self.trip_id, self.run_id, kind="tool_call", call_id=call_id,
                     content={"agent": agent, "tool": tool_name, "source_name": source_name})
        result = ToolResult(ok=False, source_name=source_name, call_id=call_id,
                            fact_type=FactType.UNVERIFIED, status="failed")
        reserved = False
        try:
            if agent not in AGENTS or (policy and agent not in policy.roles):
                raise ToolError("tool_role_forbidden", "当前角色不能调用该工具")
            # 参数及工具注册检查先执行专用校验，执行次数只计实际被允许进入工具的尝试。
            if preflight:
                preflight()
            seconds = self.ledger.start(call_id, agent, tool_name)
            reserved = True
            with execution_scope(seconds, lambda: self.ledger.cancelled(call_id), call_id=call_id, runtime=self) as scope:
                for attempt in range(self.settings.tool_max_retries + 1):
                    scope.remaining()
                    result.attempts = attempt + 1
                    try:
                        record_effect()
                        data = func()
                        scope.remaining()
                        self._authorize()
                        break
                    except ToolError as exc:
                        # 底层抛错也可能已超过租约，超时优先于解析/服务错误并禁止重试。
                        scope.remaining()
                        if not (policy and policy.read_only and exc.code in policy.retry_codes
                                and attempt < self.settings.tool_max_retries):
                            raise
                        scope.remaining()
                        self.ledger.retry(call_id)
                    except Exception:
                        # 解析或第三方异常到达得太晚时统一记超时；不能把迟到数据当成有效失败详情。
                        scope.remaining()
                        raise
            result.ok, result.data, result.fact_type = True, data, fact_type
            result.status = self._result_status(data)
            if tool_name == "search_transport" and isinstance(data, dict) and data.get("status") == "failed":
                # 请求返回不等于渠道成功；供应商全失败仍记录失败，保留结构化缺项供业务解释。
                result.ok, result.status, result.fact_type = False, "failed", FactType.UNVERIFIED
                result.error_code = data["failures"][0]["code"] if data.get("failures") else "transport_query_failed"
                result.error_message = _error_message(result.error_code)
        except (ToolError, AppError, ValidationError) as exc:
            result.error_code = "tool_invalid_arguments" if isinstance(exc, ValidationError) else exc.code
            # 异常 message/details 可能带有 URL 密钥、用户查询或外部正文，只使用稳定说明。
            result.error_message = _error_message(result.error_code)
            result.status = "cancelled" if result.error_code == "tool_cancelled" else "failed"
        except Exception as exc:
            # Diagnose code/driver failures without recording exception text,
            # locals, tool arguments, external URLs or supplier response bodies.
            frames, tb = [], exc.__traceback__
            while tb:
                filename = Path(tb.tb_frame.f_code.co_filename)
                if 'app' in filename.parts:
                    frames.append(f"{filename.name}:{tb.tb_lineno}:{tb.tb_frame.f_code.co_name}")
                tb = tb.tb_next
            logging.getLogger(__name__).warning('Tool exception type=%s frames=%s', type(exc).__name__, frames)
            result.error_code, result.error_message = "tool_exception", "工具执行异常，未产生可用结果"
        result.latency_ms = max(0, int((time.perf_counter() - started) * 1000))
        if reserved and not self.ledger.finish(call_id, result.status, result.latency_ms, result.error_code):
            result.ok, result.data, result.fact_type = False, None, FactType.UNVERIFIED
            result.status, result.error_code = "cancelled", "tool_cancelled"
            result.error_message = _error_message(result.error_code)
        # 业务结果失败和元数据保存失败分开；保存失败不重新执行有副作用的调用。
        metadata = {"call_id": call_id, "tool": tool_name, "ok": result.ok, "status": result.status,
                    "error_code": result.error_code, "source": source_name, "latency_ms": result.latency_ms,
                    "attempts": result.attempts}
        self.event(agent, "tool_call", f"工具 {tool_name}：{result.status}",
                   status="failed" if not result.ok else "warning" if result.status == "partial" else "ok",
                   payload=metadata, duration_ms=result.latency_ms)
        history.tool(self.trip_id, self.run_id, kind="tool_result", call_id=call_id, content={
            **metadata, "agent": agent, "fact_type": result.fact_type.value,
            "queried_at": result.queried_at.isoformat(), "payload_stored": False,
            "fact_payload_location": "evidence_repository", "requires_current_evidence_check": True,
        })
        trace_event("tool", "tool_finished", name=tool_name, outcome=result.status, duration=result.latency_ms)
        return result

    @staticmethod
    def _result_status(data):
        """状态仅由已注册服务的结构决定；不根据自然语言把未知价格或预约失败推断为成功。"""
        if isinstance(data, (list, tuple)) and not data:
            return "empty"
        if isinstance(data, dict):
            if data.get("status") == "partial":
                return "partial"
            if data.get("status") == "empty":
                return "empty"
            if data.get("degraded_reason") or data.get("mode") == "keyword_only":
                return "partial"
            if data.get("status") in {"empty_query", "no_match"}:
                return "empty"
        return "ok"

    def model_call(self, agent: str, summary: str, *, prompt_tokens: int = 0, completion_tokens: int = 0,
                   duration_ms: int | None = None, success: bool = True, error: str | None = None) -> None:
        self.repo.increment_run(
            self.run_id,
            model_calls=1,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
        )
        self.event(
            agent,
            "model_call",
            summary,
            status="ok" if success else "failed",
            payload={
                "mode": self.mode,
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "error": error,
            },
            duration_ms=duration_ms,
        )



def _error_message(code):
    """只向业务返回预定义解释，避免异常正文通过证据或日志泄漏密钥与私人内容。"""
    messages = {
        'mcp_setup_timeout':'交通服务握手或能力发现超时，报价查询尚未发出，请稍后重试',
        'mcp_connection_failed':'交通服务连接中断，尚未取得可用结果，请稍后重试',
        'mcp_supplier_insufficient_balance':'交通供应商账户余额不足，无法查询或刷新报价；本轮已停止继续请求',
        "transport_city_code_required": "出发地或目的地的航空城市编码尚未匹配，机票查询未发出",
        "aviation_location_not_found": "未匹配到航空地点，请补充城市及国家/地区",
        "aviation_location_ambiguous": "航空地点有多个匹配，请先明确国家、地区或对应地点",
        "aviation_location_unavailable": "航空地点检索服务暂未完成查询，请重试；并非没有航班",
        "aviation_location_invalid_response": "航空地点检索未返回可用地点资料，不能据此查询机票",
        "transport_search_incomplete": "交通查询范围尚未完整覆盖或部分渠道失败，不能判断整条路线不可达",
        "mcp_supplier_input_rejected": "交通供应商未接受查询参数，请检查城市与站点名称适配",
        "mcp_supplier_query_failed": "交通供应商返回业务查询失败，尚未取得有效报价",
        "rail_location_unavailable": "铁路城市全称需要行政地点核验，请检查地图服务配置",
        "rail_location_not_found": "未能确认铁路城市身份，请明确城市及省份",
        "rail_location_ambiguous": "铁路城市身份存在歧义，请明确城市及省份",
        "rail_location_invalid_response": "行政地点查询未返回有效城市资料",
        "mcp_response_contract_invalid": "交通服务返回的数据未能解析，查询暂未完成",
        "tool_timeout": "工具超过时间预算，未使用迟到结果",
        "tool_cancelled": "工具调用已取消，未使用返回值",
        "tool_call_budget_exceeded": "本次运行的工具调用次数已用尽",
        "tool_time_budget_exceeded": "本次运行的工具累计执行时间已用尽",
        "tool_role_forbidden": "当前角色无权调用该工具",
        "tool_invalid_arguments": "工具参数不符合 Schema",
        "tool_not_registered": "该工具未注册",
        "tool_binding_mismatch": "工具身份或旅行绑定不匹配",
        "tool_run_busy": "本次运行已有工具执行中",
        "amap_timeout": "地图服务请求超时",
        "amap_rate_limited": "地图服务请求限流",
        "amap_auth_failed": "地图服务鉴权失败",
        "flyai_not_configured": "未配置 FLYAI_API_KEY，飞猪酒店搜索未发出",
        "flyai_cli_not_installed": "飞猪搜索依赖尚未安装，请安装项目 integrations/flyai 中的依赖",
        "flyai_cli_failed": "飞猪官方 CLI 未正常完成，请检查运行环境或服务状态",
        "flyai_timeout": "飞猪酒店搜索超时，未采用迟到结果",
        "flyai_contract_invalid": "飞猪酒店搜索数据不符合契约，未采用结果",
        "flyai_service_failed": "飞猪搜索未成功，请检查账号权限或稍后重试",
        "flyai_response_too_large": "飞猪酒店搜索结果超过大小限制",
        "flyai_stay_invalid": "飞猪酒店搜索需要未来的有效入住、离店日期和城市",
        "flyai_binding_mismatch": "酒店搜索结果与当前住宿条件不一致，请重新查询",
        "flyai_offline_disabled": "离线演示不会调用飞猪真实服务",
        "hotel_quote_incomplete": "当前酒店搜索仅有展示价，缺少完整住宿报价",
    }
    return messages.get(code, "工具查询未完成，请检查配置、输入或服务状态")
