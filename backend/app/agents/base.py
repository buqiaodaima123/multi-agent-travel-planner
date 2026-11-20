"""LLM 客户端：结构化 JSON 输出、调用上限、重试与用量记录。

缺少 Key 时不会创建客户端，也不会产生隐式调用；JSON 不合法时最多修复一次，
仍失败就显式报错，不返回占位行程。
"""

from __future__ import annotations

import json
import re
import time
from contextvars import ContextVar
from typing import Any, TypeVar, Callable

from pydantic import BaseModel, ValidationError

from app.config import Settings
from app.agents.catalog import validate_model_task, validate_react_task
from app.errors import AppError, ModelOutputError
from app.prompts import Prompt, load_prompt
from app.tools.base import RunContext
from app.context.builder import ContextBuilder
from app.context.budget import resolve_budget, TokenCounter, validate_request
from app.context.contracts import ContextError

T = TypeVar("T", bound=BaseModel)
JSON_FENCE_RE = re.compile(chr(96) * 3 + r"(?:json)?\s*(.*?)" + chr(96) * 3, re.DOTALL)


def extract_json(text: str) -> Any:
    """解析一个 JSON 结果；只容忍代码围栏等包装，结构错误留给 schema 校验。"""
    if not text or not text.strip():
        raise ValueError("模型返回为空")
    fence = JSON_FENCE_RE.search(text)
    candidate = fence.group(1) if fence else text
    candidate = candidate.strip()
    try:
        return json.loads(candidate)
    except ValueError:
        start = candidate.find("{")
        end = candidate.rfind("}")
        if start >= 0 and end > start:
            return json.loads(candidate[start : end + 1])
        raise


class LLMClient:
    """无共享对话历史的单次任务客户端；角色权限、格式校验和调用上限集中在此处。"""

    def __init__(self, settings: Settings, runtime: RunContext | None = None) -> None:
        """绑定当前运行配置；离线模式不创建模型连接，也不隐式触发在线调用。"""
        self.settings = settings
        self.runtime = runtime
        self._model: Any = None
        self._counter = None
        self._counter_binding = None
        # 同一客户端可在线程中复用；发送守卫属于本次调用，不能串到另一个用户请求。
        self._prepared = ContextVar("prepared_model_context", default=None)
        self._guard_error = ContextVar("model_context_guard_error", default=None)
        if settings.llm_configured and not settings.offline_demo:
            self._build_model()

    @property
    def available(self) -> bool:
        """表示模型客户端是否已经配置，不表示本次任务已经调用过模型。"""
        return self._model is not None

    def _build_model(self) -> None:
        """构造可替换的模型适配器；自动网络重试关闭，由任务层显式限制调用次数。"""
        import httpx
        from app.context.transport import ContextChatOpenAI

        self._model = ContextChatOpenAI(
            model=self.settings.llm_model,
            api_key=self.settings.llm_api_key,
            base_url=self.settings.llm_base_url,
            temperature=self.settings.llm_temperature,
            timeout=self.settings.llm_timeout_seconds,
            max_retries=0,
            http_client=httpx.Client(event_hooks={"request": [self._guard_http_request]}),
        )

    def _guard_http_request(self, request):
        """在 SDK 最终序列化后、实际发送前检查，不能漏掉适配器新增的消息、工具定义等开销。"""
        state = self._prepared.get()
        if state is None:
            raise ContextError("模型请求没有经过上下文构建器", code="context_request_unprepared")
        builder, prepared, call = state
        try:
            body = json.loads(request.content)
            if body.get("model") != prepared.body["model"]:
                raise ContextError("发送时模型与预算绑定不一致", code="context_request_changed")
            actual_messages = body.get("messages", [])
            if len(actual_messages) != len(prepared.messages) or any(
                actual.get("role") != expected["role"] or actual.get("content") != expected["content"]
                for actual, expected in zip(actual_messages, prepared.messages)
            ):
                raise ContextError("发送时消息角色或内容偏离已组装上下文", code="context_request_changed")
            output = body.get("max_tokens", body.get("max_completion_tokens"))
            if output != prepared.budget.output_reserve:
                raise ContextError("发送时输出预留与预算不一致", code="context_request_changed")
            builder.revalidate(prepared)
            actual_estimate = validate_request(body, prepared.budget, self._counter)
            prepared.stats["wire_estimated_input"] = actual_estimate
            if self.runtime:
                self.runtime.event(prepared.stats["agent"], "context_wire_checked", "最终序列化请求通过预算检查",
                                   payload={"estimated_input": actual_estimate, "count_method": self._counter.method})
            from app.workflow.task_lease import record_effect
            record_effect()
            call.start()
        except ContextError as exc:
            # SDK 会包装网络钩子异常，保留稳定业务错误，不能误报成普通网络失败再静默降级。
            self._guard_error.set(exc)
            raise

    def _check_budget(self) -> None:
        """普通调用和格式修复共享同一运行预算，避免修复绕过调用上限。"""
        if self.runtime is None:
            return
        run = self.runtime.repo.get_run(self.runtime.run_id)
        if run and int(run.get("model_calls") or 0) >= self.settings.max_model_calls_per_run:
            raise AppError(
                "本次运行已达到模型调用上限 "
                f"({self.settings.max_model_calls_per_run} 次)，已停止继续调用，等待用户决定",
                code="model_call_budget_exceeded",
                status_code=429,
            )

    def invoke_json(
        self,
        *,
        agent: str,
        prompt_name: str,
        payload: dict[str, Any],
        schema: type[T],
        repair: bool = True,
    ) -> T:
        """按角色契约执行结构化任务，最多发起一次保留原任务的格式修复。

        角色、任务和返回类型先校验，提示词版本取当前客户端配置；随后将同一份
        JSON Schema 发给模型并用于本地校验。模型知道的结构与程序接受的结构一致。
        """
        validate_model_task(agent, prompt_name, schema.__name__)
        return self._invoke(agent=agent, prompt_name=prompt_name, payload=payload,
                            schema=schema, repair=repair)

    def invoke_action(
        self,
        *,
        agent: str,
        prompt_name: str,
        payload: dict[str, Any],
        schema: type[T],
        repair: bool = True,
    ) -> T:
        """有限 ReAct 循环中的单步决策；任务由目录中的 react 任务白名单校验。

        与普通结构化任务共用同一上下文预算、发送守卫和调用上限，区别只是任务归属：
        研究/交通/修复是工具工作流，只有声明过的 react 任务可以产生模型决策。
        """
        validate_react_task(agent, prompt_name, schema.__name__)
        return self._invoke(agent=agent, prompt_name=prompt_name, payload=payload,
                            schema=schema, repair=repair)

    def _invoke(
        self,
        *,
        agent: str,
        prompt_name: str,
        payload: dict[str, Any],
        schema: type[T],
        repair: bool = True,
    ) -> T:
        if not self._model:
            raise AppError(
                "LLM 未配置或当前为离线演示模式，不能调用模型",
                code="llm_not_configured",
                status_code=409,
            )
        prompt: Prompt = load_prompt(prompt_name, self.settings.prompt_version)
        if self.runtime:
            # 只记录来源与摘要，不把用户资料或完整提示词重复写进执行日志。
            self.runtime.event(
                agent, "prompt_selected", f"选择提示词 {prompt.name}:{prompt.version}",
                payload={"task": prompt.name, "version": prompt.version, "assets": list(prompt.assets),
                         "prompt_sha256": prompt.digest, "output_schema": schema.__name__},
            )
        self._check_budget()
        selected_payload = {}
        truncation_retried = False
        def call_with_truncation_retry(data, *, format_repair=False, capture=None):
            nonlocal truncation_retried
            from app.context.budget import official_flash
            try:
                return self._call(agent, prompt, data, schema=schema, repair=format_repair,
                                  capture=capture, disable_thinking=truncation_retried)
            except ContextError as exc:
                if exc.code != 'context_output_limit' or truncation_retried or not official_flash(self.settings):
                    raise
                self._check_budget()
                truncation_retried = True
                if self.runtime:
                    self.runtime.event(agent, 'model_truncation_retry', '模型输出截断，重新执行一次并关闭思考模式',
                                       status='warning', payload={'code': exc.code})
                return self._call(agent, prompt, data, schema=schema, repair=format_repair,
                                  capture=capture, disable_thinking=True)

        raw = call_with_truncation_retry(payload, capture=lambda data: selected_payload.update(data))
        try:
            data = extract_json(raw)
            return schema.model_validate(data)
        except (ValueError, ValidationError) as exc:
            if not repair:
                raise ModelOutputError(
                    f"{agent} 返回的 JSON 不合法，输出结构未通过校验",
                    code="model_json_invalid",
                    details={"output_chars": len(raw)},
                ) from exc
            if self.runtime:
                self.runtime.event(
                    agent,
                    "model_repair",
                    f"{agent} 输出 JSON 不合法，发起一次修复调用",
                    status="warning",
                    payload={"error_type": type(exc).__name__, "output_chars": len(raw)},
                )
            self._check_budget()
            # 原需求、锁定项、修改范围和证据必须保留。只发错误文本会使模型在修复时
            # 丢失任务背景，可能生成结构合法但与用户要求无关的结果。
            repair_payload = {
                **selected_payload,
                "_format_repair": {
                    "invalid_output": raw, "validation_error": self._validation_error(exc),
                    "instruction": "修复上一输出的 JSON 结构，继续遵守原任务、范围与证据；只输出 JSON。",
                },
            }
            raw2 = call_with_truncation_retry(repair_payload, format_repair=True)
            try:
                data = extract_json(raw2)
                return schema.model_validate(data)
            except (ValueError, ValidationError) as exc2:
                raise ModelOutputError(
                    f"{agent} 在修复后输出结构仍未通过校验",
                    code="model_json_invalid",
                    details={"output_chars": len(raw2)},
                ) from exc2

    def _call(
        self, agent: str, prompt: Prompt, payload: dict[str, Any], *, schema: type[T], repair: bool = False,
        capture: Callable[[dict], None] | None = None, disable_thinking: bool = False,
    ) -> str:
        """发送角色规则与任务数据，并记录真实用量；失败只记失败，不生成兜底结果。"""
        from langchain_core.messages import convert_to_messages

        # 结构契约来自代码，而非手写 JSON 示例。动态 schema 避免新增字段后提示词
        # 仍要求旧格式；任务资料保留为 HumanMessage 数据，不升级为系统指令。
        budget = resolve_budget(self.settings, agent)
        if self._counter is None or self._counter_binding != budget.binding:
            self._counter, self._counter_binding = TokenCounter(self.settings, budget), budget.binding
        builder = ContextBuilder(budget, self._counter, runtime=self.runtime,
            history_share=self.settings.context_history_share, recent_share=self.settings.context_recent_share)
        try:
            prepared = builder.build(agent=agent, prompt=prompt, payload=payload, schema=schema,
                                     model=self.settings.llm_model, preserve_selected=repair)
        except ContextError as exc:
            if self.runtime:
                # 事件里带上估算与上限，便于从执行记录直接看出是静态开销还是任务过大；
                # details 只含数字与错误码，不含任务正文。
                self.runtime.event(agent, "context_rejected", "上下文未通过检查，未发起模型调用",
                                   status="failed", payload={"code": exc.code, "details": exc.details})
            raise
        if self.runtime:
            self.runtime.event(agent, "context_prepared", "按角色组装并检查完整模型请求", payload=prepared.stats)
        builder.revalidate(prepared)
        if capture:
            capture(prepared.payload)
        from app.workflow.telemetry import Call
        call = Call("llm", prompt.name, run=self.runtime.run_id if self.runtime else None,
                    agent=agent, model=self.settings.llm_model, lazy=True)
        prepared_token = self._prepared.set((builder, prepared, call))
        error_token = self._guard_error.set(None)
        started = time.perf_counter()
        try:
            from app.context.budget import official_flash
            options = {"max_tokens": budget.output_reserve}
            if official_flash(self.settings):
                options["reasoning_effort"] = "low"
                if disable_thinking:
                    options["extra_body"] = {"thinking": {"type": "disabled"}}
            response = self._model.invoke(convert_to_messages(prepared.messages), **options)
            from app.workflow.task_lease import check_lease
            check_lease()
        except BaseException as exc:
            call.error_code = getattr(exc, "code", type(exc).__name__)
            call.finish("failed" if isinstance(exc, Exception) else "unknown")
            if not isinstance(exc, Exception):
                raise
            guarded = self._guard_error.get()
            if guarded is not None:
                raise guarded from exc
            duration = int((time.perf_counter() - started) * 1000)
            if self.runtime:
                self.runtime.model_call(
                    agent,
                    f"{agent} 模型调用失败：{type(exc).__name__}",
                    duration_ms=duration,
                    success=False,
                    error=type(exc).__name__,
                )
            raise AppError(
                f"模型调用失败：{type(exc).__name__}",
                code="llm_call_failed",
                status_code=502,
            ) from exc
        finally:
            self._prepared.reset(prepared_token)
            self._guard_error.reset(error_token)
        duration = int((time.perf_counter() - started) * 1000)
        # 兼容字符串与分块文本返回；token 用量只读取服务提供的元数据，不按字数编造。
        content = response.content
        if isinstance(content, list):
            content = "".join(str(part.get("text", "")) if isinstance(part, dict) else str(part) for part in content)
        text = str(content)
        metadata = getattr(response, "response_metadata", {}) or {}
        truncated = metadata.get('finish_reason') == 'length'
        prompt_tokens = 0
        completion_tokens = 0
        usage = getattr(response, "usage_metadata", None) or {}
        if isinstance(usage, dict):
            prompt_tokens = int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0)
            completion_tokens = int(usage.get("output_tokens") or usage.get("completion_tokens") or 0)
        if not prompt_tokens:
            metadata = getattr(response, "response_metadata", {}) or {}
            token_usage = metadata.get("token_usage") or {}
            prompt_tokens = int(token_usage.get("prompt_tokens") or 0)
            completion_tokens = int(token_usage.get("completion_tokens") or 0)
        if prompt_tokens or completion_tokens:
            call.tokens = (prompt_tokens, completion_tokens)
        call.error_code = "context_output_limit" if truncated else None
        call.finish("failed" if truncated else "ok")
        if self.runtime:
            self.runtime.model_call(
                agent,
                f"{agent} 模型调用（{prompt.name}:{prompt.version}{'，修复' if repair else ''}）",
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                duration_ms=duration,
                success=not truncated,
                error='context_output_limit' if truncated else None,
            )
            estimate = prepared.stats.get("wire_estimated_input", prepared.stats["estimated_input"])
            self.runtime.event(agent, "context_usage", "记录输入估算与服务实际用量差异", payload={
                "estimated_input": estimate, "actual_input": prompt_tokens or None,
                "actual_output": completion_tokens or None, "count_method": self._counter.method,
                "estimate_error": estimate - prompt_tokens if prompt_tokens else None,
                "finish_reason": metadata.get('finish_reason'), "output_chars": len(text)})
        self._counter.calibrate(prepared.stats.get("wire_estimated_input", prepared.stats["estimated_input"]), prompt_tokens)
        metadata = getattr(response, "response_metadata", {}) or {}
        if metadata.get("finish_reason") == "length":
            # 输出被预留上限截断：不解析、不修复残缺 JSON（既有规则）。
            # 附加无正文的诊断计数，用于区分"内容写得长"与"数组重复循环"：
            # day_index/type 的出现次数远超本次天数时，说明是模型重复而不是任务规模。
            raise ContextError(
                f"{agent} 模型输出达到预留上限（{budget.output_reserve} tokens），结果不完整："
                f"本次约 {completion_tokens or '?'} tokens / {len(text)} 字符；"
                "本阶段输出未完成，已保存的条件和方案保留；请查看对应 Agent 的运行记录",
                code="context_output_limit",
                details={"agent": agent, "output_chars": len(text), "completion_tokens": completion_tokens or None,
                         "output_reserve": budget.output_reserve,
                         "day_marker_count": text.count('"day_index"'),
                         "item_marker_count": text.count('"type"'),
                         "remedy": "raise_output_reserve_or_shorten_task"},
            )
        return text

    @staticmethod
    def _validation_error(exc):
        """修复只传结构错误位置/类型，不把异常对象和隐含输入复制到日志；失败输出本身完整保留。"""
        if isinstance(exc, ValidationError):
            return [{"loc": item["loc"], "type": item["type"]} for item in exc.errors()]
        return {"type": type(exc).__name__, "message": "输出无法解析为有效 JSON"}
