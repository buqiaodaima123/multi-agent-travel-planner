"""有边界的自主工具循环（ReAct）。

每轮由模型输出**一个**动作：调用某个已绑定工具，或结束并给出状态。代码负责校验
工具白名单、执行、把结构化 observation 回传，并在轮次/调用/耗时/预算用尽时退出。
这里不记录也不展示模型内部思维链，只保留行动摘要、参数摘要与结果摘要。

为什么用结构化动作协议而不是原生 function calling：现有模型客户端把整个请求交给
上下文预算、Schema 与发送守卫检查，附带 model 参数的原生工具调用会绕过这些边界。
因此每轮仍是一次受同一套预算约束的结构化调用，observation 作为下一轮输入。
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Literal

from pydantic import BaseModel, Field

from app.agents.base import LLMClient
from app.errors import AppError, ModelOutputError
from app.tools.base import RunContext, ToolResult
from app.tools.registry import BoundTool

TERMINAL = Literal["completed", "needs_user_input", "tool_unavailable", "evidence_insufficient",
                   "budget_exhausted", "infeasible"]


class ReactAction(BaseModel):
    """单步动作；不是最终答案，也不承载完整行程。"""

    action: Literal["call_tool", "finish"] = "finish"
    tool: str = Field(default="", max_length=60, description="action=call_tool 时取 available_tools 中的名字")
    arguments: dict[str, Any] = Field(default_factory=dict, description="工具参数，必须符合该工具 Schema")
    reason: str = Field(default="", max_length=240, description="这一步的行动理由摘要，不是内部思考")
    status: TERMINAL = "completed"
    summary: str = Field(default="", max_length=400, description="action=finish 时的结果摘要")


@dataclass(frozen=True)
class ReactBudget:
    max_rounds: int = 3
    max_tool_calls: int = 4
    max_seconds: float = 60.0

    def public(self) -> dict[str, Any]:
        return {"max_rounds": self.max_rounds, "max_tool_calls": self.max_tool_calls,
                "max_seconds": self.max_seconds}


@dataclass
class Observation:
    tool: str
    arguments: dict[str, Any]
    ok: bool
    status: str
    summary: str
    data: Any = None
    error_code: str | None = None
    source: str = ""
    fact_type: str = "unverified"
    queried_at: str = ""
    valid_until: str | None = None
    duration_ms: int = 0

    def public(self) -> dict[str, Any]:
        return {"tool": self.tool, "arguments": self.arguments, "ok": self.ok, "status": self.status,
                "summary": self.summary, "error_code": self.error_code, "source": self.source,
                "fact_type": self.fact_type, "queried_at": self.queried_at,
                "valid_until": self.valid_until, "duration_ms": self.duration_ms}


@dataclass
class ReactResult:
    status: TERMINAL = "completed"
    summary: str = ""
    observations: list[Observation] = field(default_factory=list)
    actions: list[dict[str, Any]] = field(default_factory=list)
    rounds: int = 0
    tool_calls: int = 0
    stopped_reason: str = ""
    final: dict[str, Any] = field(default_factory=dict)

    def observation_data(self, tool: str) -> list[Any]:
        return [item.data for item in self.observations if item.tool == tool and item.ok]

    def public(self) -> dict[str, Any]:
        return {"status": self.status, "summary": self.summary, "rounds": self.rounds,
                "tool_calls": self.tool_calls, "stopped_reason": self.stopped_reason,
                "actions": self.actions,
                "observations": [item.public() for item in self.observations]}


def _truncate(value: Any, limit: int = 1200) -> Any:
    """observation 只回传结构化摘要，避免把整份供应商响应塞回上下文。"""
    if hasattr(value, "model_dump"):
        try:
            value = value.model_dump(mode="json")
        except Exception:
            return str(value)[:limit]
    if isinstance(value, str):
        return value if len(value) <= limit else value[:limit] + "…"
    if isinstance(value, (list, tuple)):
        return [_truncate(item, limit) for item in list(value)[:12]]
    if isinstance(value, dict):
        return {key: _truncate(item, limit) for key, item in list(value.items())[:20]}
    return value


def _result_summary(tool: str, result: ToolResult) -> str:
    if not result.ok:
        return f"{tool} 未完成：{result.error_message or result.error_code or '未知原因'}"
    data = result.data
    if isinstance(data, list):
        return f"{tool} 返回 {len(data)} 条结果"
    if isinstance(data, dict):
        for key in ("offers", "chunks", "items", "pois", "legs"):
            if isinstance(data.get(key), list):
                return f"{tool} 返回 {len(data[key])} 条 {key}"
        if "count" in data:
            return f"{tool} 返回 {data['count']} 条结果"
        return f"{tool} 返回结构化结果（{len(data)} 个字段）"
    return f"{tool} 已完成"


def _validity(data: Any) -> str | None:
    """从工具结果提取最近的失效时间；没有明确有效期就保持 None。"""
    if not isinstance(data, dict):
        return None
    candidates: list[str] = []
    for key in ("valid_until", "refresh_after"):
        value = data.get(key)
        if isinstance(value, str):
            candidates.append(value)
    offers = data.get("offers")
    if isinstance(offers, list):
        for offer in offers:
            if not isinstance(offer, dict):
                continue
            for key in ("supplier_valid_until", "refresh_after"):
                value = offer.get(key)
                if isinstance(value, str):
                    candidates.append(value)
    return min(candidates) if candidates else None


def run_react(
    *,
    llm: LLMClient,
    runtime: RunContext,
    agent: str,
    prompt_name: str,
    goal: str,
    mode: str,
    tools: dict[str, BoundTool],
    hard_constraints: dict[str, Any],
    budget: ReactBudget | None = None,
    seed: dict[str, Any] | None = None,
    extract: Callable[[ReactResult], dict[str, Any]] | None = None,
) -> ReactResult:
    """执行有限工具循环；所有退出都以明确状态返回，不把失败伪装成完成。"""
    budget = budget or ReactBudget()
    result = ReactResult()
    if not llm.available:
        result.status, result.stopped_reason = "tool_unavailable", "模型未配置，不能进行工具决策"
        result.summary = "未配置模型客户端，保留确定性查询结果"
        return result
    if not tools:
        result.status, result.stopped_reason = "tool_unavailable", "没有可用工具"
        result.summary = "该任务没有可调用的已授权工具"
        return result
    started = time.monotonic()
    seen: dict[str, Observation] = {}
    log: list[dict[str, Any]] = []
    tool_index = {
        name: {"name": name,
               "description": (getattr(getattr(tool, "tool", None), "description", "") or "").strip()[:200],
               "parameters": _schema_summary(tool)}
        for name, tool in tools.items()
    }
    for round_index in range(1, budget.max_rounds + 1):
        if time.monotonic() - started > budget.max_seconds:
            result.status, result.stopped_reason = "budget_exhausted", "工具循环超过时间预算"
            break
        if result.tool_calls >= budget.max_tool_calls:
            result.status, result.stopped_reason = "budget_exhausted", "工具调用次数已用尽"
            break
        payload = {
            "goal": goal,
            "mode": mode,
            "available_tools": list(tool_index.values()),
            "hard_constraints": hard_constraints,
            "action_log": log,
            "budget": {**budget.public(), "remaining_tool_calls": budget.max_tool_calls - result.tool_calls,
                       "remaining_rounds": budget.max_rounds - round_index + 1},
            # 资料来源与时间必须随结果返回，模型不能只用文字断言"查过了"。
            "observation_policy": "工具结果由代码执行；只依据 action_log 中的 observation 判断，不能编造结果",
            **(seed or {}),
        }
        try:
            action = llm.invoke_action(agent=agent, prompt_name=prompt_name, payload=payload, schema=ReactAction)
        except (AppError, ModelOutputError) as exc:
            result.status = "tool_unavailable"
            error_code = getattr(exc, 'code', type(exc).__name__)
            result.stopped_reason = f"工具决策模型未能完成：{error_code}"
            result.summary = "工具决策调用失败，保留已有查询结果"
            runtime.event(agent, "react_round", result.stopped_reason, status="failed",
                          payload={"round": round_index, "error": type(exc).__name__, "error_code": error_code})
            break
        result.rounds = round_index
        log.append({"round": round_index, "action": action.action, "tool": action.tool,
                    "arguments": action.arguments, "reason": action.reason})
        result.actions.append({"round": round_index, "action": action.action, "tool": action.tool,
                               "arguments": action.arguments, "reason": action.reason,
                               "status": action.status})
        if action.action == "finish":
            result.status = action.status
            result.summary = action.summary
            result.stopped_reason = "模型结束工具循环"
            break
        if action.tool not in tools:
            observation = Observation(tool=action.tool or "unknown", arguments=action.arguments, ok=False,
                                      status="failed", error_code="tool_role_forbidden",
                                      summary="该工具不在本角色白名单内，未执行")
            result.observations.append(observation)
            log.append({"round": round_index, "observation": observation.public()})
            continue
        key = f"{action.tool}:{json.dumps(action.arguments, sort_keys=True, ensure_ascii=False, default=str)}"
        if key in seen:
            # 不重复执行相同参数：既不浪费预算，也不把缓存结果当成新证据。
            previous = seen[key]
            duplicate = Observation(tool=action.tool, arguments=action.arguments, ok=False,
                                    status="failed", error_code="duplicate_tool_query",
                                    summary=f"相同参数已查询过，复用上一结果：{previous.summary}",
                                    data=previous.data, source=previous.source)
            result.observations.append(duplicate)
            log.append({"round": round_index, "observation": duplicate.public()})
            runtime.event(agent, "react_duplicate", "重复参数的工具调用未执行", status="warning",
                          payload={"tool": action.tool, "arguments": action.arguments})
            continue
        result.tool_calls += 1
        call_started = time.perf_counter()
        cache_key = _observation_cache_key(runtime, agent, tools[action.tool], action.arguments)
        from app.domain.planning_cache import evidence_available
        cached = runtime.repo.read_planning_cache(runtime.trip_id, cache_key) if cache_key else None
        if cached and evidence_available(runtime.repo, cached):
            observation = Observation(**cached['observation'])
            observation.tool = action.tool
            result.tool_calls -= 1
            runtime.event(agent, 'react_cache_hit', '复用仍有效的工具 observation', payload={'tool': action.tool})
        else:
            tool_result = runtime.invoke_tool(agent, tools[action.tool], action.arguments)
            observation = Observation(
                tool=action.tool, arguments=action.arguments, ok=tool_result.ok, status=tool_result.status,
                summary=_result_summary(action.tool, tool_result),
                data=_json_data(tool_result.data) if tool_result.ok else None,
                error_code=tool_result.error_code, source=tool_result.source_name,
                fact_type=tool_result.fact_type.value,
                queried_at=tool_result.queried_at.isoformat(),
                valid_until=_validity(_json_data(tool_result.data)) if tool_result.ok else None,
                duration_ms=int((time.perf_counter() - call_started) * 1000),
            )
            if cache_key and observation.ok and observation.status == 'ok' and observation.data:
                _cache_observation(runtime, cache_key, tools[action.tool].name, observation)
        result.observations.append(observation)
        seen[key] = observation
        log.append({"round": round_index, "observation": {**observation.public(), "data": _truncate(observation.data)}})
        runtime.event(
            agent, "react_observation", observation.summary,
            status="ok" if observation.ok else "failed",
            payload={"tool": action.tool, "arguments": action.arguments,
                     "ok": observation.ok, "error_code": observation.error_code,
                     "duration_ms": observation.duration_ms},
        )
    else:
        result.status, result.stopped_reason = "budget_exhausted", "达到最大轮次仍未结束"
    if result.status == "completed" and prompt_name in {"research_react", "transport_react"} and not any(
            item.ok and item.status in {"ok", "partial"} for item in result.observations):
        result.status = "evidence_insufficient"
        result.stopped_reason = "没有成功 observation，不能声明查询完成"
        result.summary = result.stopped_reason
    if result.status == "completed" and not result.summary:
        result.summary = "工具循环完成"
    if result.status == "budget_exhausted":
        result.summary = result.summary or "工具循环已达到预算上限，保留已完成结果"
    if extract is not None:
        result.final = extract(result)
    runtime.event(
        agent, "react_finished", f"工具循环结束：{result.status}（{result.rounds} 轮 / {result.tool_calls} 次调用）",
        status="ok" if result.status == "completed" else "warning",
        payload=result.public(),
    )
    return result


def _json_data(value):
    return json.loads(json.dumps(value, ensure_ascii=False, default=lambda item:
        item.model_dump(mode="json") if hasattr(item, 'model_dump') else
        item.isoformat() if hasattr(item, 'isoformat') else str(item)))


def _observation_cache_key(runtime, agent, tool, arguments):
    from app.domain.planning_cache import cache_key
    from app.tools.registry import TOOL_POLICIES
    policy = TOOL_POLICIES.get(tool.name)
    if not tool.cache_scope or not policy or not policy.read_only or agent not in policy.roles:
        return None
    # 缓存不能绕过工具票据的身份、旅行归属或参数校验。
    if tool.trip_id != runtime.trip_id or tool.actor != runtime.actor or tool.memory_owner != runtime.memory_owner:
        return None
    try:
        tool.args_schema.model_validate(arguments)
    except Exception:
        return None
    runtime._authorize()
    return cache_key('react-observation', {'tool': tool.name, 'scope': tool.cache_scope,
        'arguments': arguments, 'owner': runtime.memory_owner, 'actor': str(runtime.actor),
        'offline': runtime.settings.offline_demo})


def _cache_observation(runtime, key, tool_name, observation):
    from datetime import datetime, timedelta
    from app.domain.models import Evidence, now_local
    ttl = 600 if tool_name == 'amap_weather' else 1800 if 'route' in tool_name else 21600
    if observation.valid_until:
        deadline = datetime.fromisoformat(observation.valid_until)
        ttl = min(ttl, (deadline - datetime.now(deadline.tzinfo)).total_seconds())
    if ttl <= 0:
        return
    evidence = Evidence(trip_id=runtime.trip_id, kind='tool_observation', title=tool_name,
        summary=observation.summary, source_name=observation.source, fact_type=observation.fact_type,
        retrieved_at=datetime.fromisoformat(observation.queried_at),
        valid_until=now_local() + timedelta(seconds=ttl), payload={'data': observation.data})
    runtime.repo.save_evidence([evidence])
    runtime.repo.write_planning_cache(runtime.trip_id, key,
        {'observation': asdict(observation), 'evidence': [evidence.model_dump(mode='json')]}, ttl)


def _schema_summary(tool: BoundTool) -> dict[str, Any]:
    schema = getattr(tool, "args_schema", None)
    if schema is None:
        return {"type": "object", "properties": {}}
    try:
        data = schema.model_json_schema()
    except Exception:
        return {"type": "object", "properties": {}}
    return {"type": "object", "properties": data.get("properties", {}),
            "required": data.get("required", []), "additionalProperties": False}
