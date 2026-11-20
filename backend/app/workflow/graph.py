"""LangGraph 工作流：协调 → 需求确认 → 资料 → 交通 → 规划 → 核验 → 人工确认。

需求确认、行程确认、修改提案确认均通过 interrupt 暂停并持久化；
取消不会产生正式版本，旧提案提交会被版本检查拒绝。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from langgraph.graph import END, StateGraph
from langgraph.types import Command, interrupt

from app.agents.base import LLMClient
from app.agents.catalog import AGENTS, get_agent_definition
from app.agents.coordinator import CoordinatorAgent, CoordinatorDecision, RevisionIntent, apply_requirements_patch, normalize_requirements
from app.agents.planner import PlannerAgent
from app.agents.research import ResearchAgent, ResearchResult
from app.agents.transport import TransportAgent
from app.agents.validator import ValidatorAgent
from app.config import Settings
from app.context.history import InteractionHistory, interaction_scope
from app.domain.models import (
    BudgetBreakdown,
    ChangeProposal,
    DayPlan,
    Evidence,
    FactType,
    ItineraryVersion,
    PoiInfo,
    ProposalStatus,
    Severity,
    TransportOption,
    TransportPlan,
    Trip,
    TripRequirements,
    TripStage,
    ValidationIssue,
    VersionStatus,
    WeatherDay,
    deep_merge,
    new_id,
    now_local,
)
from app.domain.rules import build_budget, check_requirements, diff_days, has_errors, unresolved_errors
from app.errors import AppError, ConflictError, NotFoundError, ToolError
from app.memory import MemoryService
from app.memory.context import build_query
from app.memory.contracts import MemoryResult, MemoryTask
from app.memory.effects import apply_transport_report, interpret_effects, merge_effects
from app.retrieval.store import DocumentStore
from app.storage.db import Repository
from app.tools.amap import AmapClient
from app.tools.base import RunContext
from app.tools.memory import create_memory_search_tool
from app.prompts import load_prompt
from app.workflow.state import TravelState


@dataclass
class WorkflowResult:
    trip: Trip
    state: dict[str, Any]
    pending: dict[str, Any] | None
    run_id: str
    status: str
    error: str | None = None


def _pending_action(kind: str, title: str, message: str, data: dict[str, Any]) -> dict[str, Any]:
    return {"type": kind, "title": title, "message": message, "data": data}


class TripWorkflow:
    def __init__(self, settings: Settings, repo: Repository, store: DocumentStore) -> None:
        self.settings = settings
        self.repo = repo
        self.store = store
        self.history = InteractionHistory(repo)
        # 工作流只依赖统一记忆入口；类型规则与 SQLite 更新由下层分别处理。
        # 传入 settings 让排序权重/向量开关/约束上限来自配置，而不是散落常量。
        self.memory = MemoryService(repo, settings=settings)
        self._lock = threading.RLock()
        from app.storage.checkpoints import open_checkpoints
        self.saver, self._checkpoint_conn = open_checkpoints(settings)
        self.graph = self._build_graph()

    def close(self):
        self._checkpoint_conn.close()

    # ---------------------------------------------------------------- helpers
    def _trip(self, state: TravelState) -> Trip:
        trip = self.repo.get_trip(state["trip_id"])
        if not trip:
            raise NotFoundError(f"旅行不存在：{state['trip_id']}")
        return trip

    def _runtime(self, state: TravelState) -> RunContext:
        runtime = RunContext(self.repo, state["trip_id"], state["run_id"], mode=state.get("mode", "real"), settings=self.settings)
        runtime.snapshot_planning = state.get('saved_execution') is not None or bool(state.get('draft_edit'))
        return runtime

    def _req(self, state: TravelState, trip: Trip) -> TripRequirements:
        data = state.get("requirements") or trip.requirements.model_dump(mode="json")
        req = normalize_requirements(TripRequirements.model_validate(data))
        req._offline_demo = self.settings.offline_demo
        return req

    def _amap(self) -> AmapClient | None:
        if self.settings.offline_demo or not self.settings.amap_configured:
            return None
        from app.storage.public_cache import public_cache
        return AmapClient(self.settings.amap_api_key, timeout=self.settings.tool_timeout_seconds, public_cache=public_cache(self.settings))

    def _llm(self, runtime: RunContext) -> LLMClient:
        return LLMClient(self.settings, runtime)

    def _save_trip(self, trip: Trip, **updates: Any) -> Trip:
        for key, value in updates.items():
            setattr(trip, key, value)
        trip.updated_at = now_local()
        return self.repo.save_trip(trip)

    def _title(self, req: TripRequirements) -> str:
        if req.origin_city and req.destination_city:
            date_part = ""
            if req.start_date:
                date_part = f" {req.start_date.isoformat()}"
                if req.end_date:
                    date_part += f"–{req.end_date.isoformat()}"
            return f"{req.origin_city} → {req.destination_city}{date_part}"
        return "未命名旅行"

    def _windows_from_state(self, state: TravelState) -> dict[int, tuple[datetime, datetime]]:
        return {
            int(index): (datetime.fromisoformat(value[0]), datetime.fromisoformat(value[1]))
            for index, value in (state.get("windows") or {}).items()
        }

    def _read_memory(self, req: TripRequirements, trip: Trip, runtime: RunContext,
                     task: MemoryTask, text: str = "", *, use_message_context=False) -> MemoryResult:
        """节点边界重查当前版本；事件只说明取出了什么，不宣称约束已执行。"""
        search = create_memory_search_tool(self.memory, trip.id, lambda: req,
                                           use_message_context=use_message_context)
        call = runtime.invoke_tool(task, search, {"task": task, "query": text})
        if not call.ok:
            # 记忆失败必须阻断，已存在限制不能因工具失败被当成空约束继续规划。
            from app.context.contracts import ContextError
            raise ContextError(call.error_message, code=call.error_code or "memory_constraints_unavailable")
        result = MemoryResult.model_validate(call.data)
        runtime.event(task, "memory_retrieval", "读取当前适用记忆，保留来源与适用理由", payload={
            "constraints": [{"id": hit.memory_id, "version": hit.version, "reasons": hit.reasons}
                            for hit in result.constraints],
            "preferences": [{"id": hit.memory_id, "version": hit.version, "reasons": hit.reasons}
                            for hit in result.preferences],
            "needs_context": len(result.needs_context), "conflicts": len(result.conflicts),
            "omitted_preferences": result.omitted_preferences,
            "diagnostics": result.diagnostics.model_dump(mode="json"),
        })
        return result

    # ---------------------------------------------------------------- nodes
    def coordinator_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        stage = TripStage(state.get("stage") or trip.stage.value)
        if state.get("isolated_revision"):
            accepted = self.repo.get_version(trip.accepted_version_id) if trip.accepted_version_id else None
        else:
            accepted = self.repo.get_accepted_version(trip.id)
        accepted_summary = (
            f"版本 {accepted.version_number}：{accepted.summary}" if accepted else "暂无已确认行程"
        )
        message = state.get("message", "")
        saved_execution = state.get("saved_execution")
        decision = CoordinatorDecision(requirements=req, intent="revise" if saved_execution.get("scope") and accepted else "plan",
            revision=RevisionIntent(scope_day_indexes=saved_execution["scope"], instruction=saved_execution.get("instruction", message))
                if saved_execution.get("scope") and accepted else None,
            mode="saved_conditions") if saved_execution is not None else CoordinatorAgent(self.settings, self._llm(runtime)).decide(
            req=req,
            message=message,
            stage=stage,
            accepted_summary=accepted_summary,
            runtime=runtime,
            memory_context=self._read_memory(req, trip, runtime, "coordinator", message,
                                              use_message_context=True).model_dump(mode="json"),
        )
        # 用户回答记忆补问时，继续此前明确的局部任务，避免“只改第二天”变成全量规划。
        # 用户新提出 revise 时使用新范围；否则保留服务端保存的范围及原基准版本。
        deferred = state.get("deferred_revision")
        if deferred and decision.intent != "revise":
            if not accepted or accepted.id != deferred.get("base_version_id"):
                raise ConflictError("补问期间正式行程版本发生变化，请重新说明修改范围。")
            decision.intent = "revise"
            decision.revision = RevisionIntent(
                scope_day_indexes=deferred["scope_day_indexes"],
                instruction=deferred["instruction"] + "\n补充说明：" + message,
            )
        from app.domain.destination import resolve_intent
        destination_questions=resolve_intent(decision.requirements,message,self._amap(),runtime) if not accepted else []
        if destination_questions:
            decision.intent="clarify"
            decision.questions=destination_questions+decision.questions
        trip.requirements = decision.requirements
        trip.title = self._title(decision.requirements)
        memory_id = state.get("memory_id")
        if decision.memory_suggestion:
            memory = self.memory.propose(
                key=decision.memory_suggestion.key,
                value=decision.memory_suggestion.value,
                source_text=message,
                trip_id=trip.id,
                # 记录真实来源运行；消息正文与该运行一起定位到原始提取场景。
                source_run_id=state["run_id"],
                subject=decision.memory_suggestion.subject,
                scope=decision.memory_suggestion.scope,
                scope_value=decision.memory_suggestion.scope_value,
                conditions=decision.memory_suggestion.conditions,
                strength=decision.memory_suggestion.strength,
            )
            memory_id = memory.id
            runtime.event(
                "coordinator",
                "memory",
                f"建议记住偏好：{memory.value}（等待用户确认，未生效）",
                status="waiting",
                payload={"memory_id": memory.id, "key": memory.key, "value": memory.value},
            )
        runtime.event(
            "coordinator",
            "decision",
            f"识别意图：{decision.intent}；补齐字段：{decision.patch_fields or '无'}",
            payload={
                "intent": decision.intent,
                "patch_fields": decision.patch_fields,
                "missing": [m.field for m in decision.requirements.required_missing()],
                "mode": decision.mode,
            },
        )

        # 协调器更新需求后重新判断适用性；不能拿更新前的条件决定是否放行。
        memory_context = self._read_memory(decision.requirements, trip, runtime, "coordinator", message)
        if memory_context.questions:
            self._save_trip(trip)
            deferred_revision = None
            if decision.intent == "revise" and decision.revision and accepted:
                deferred_revision = {
                    **decision.revision.model_dump(), "base_version_id": accepted.id,
                }
            return {
                "requirements": decision.requirements.model_dump(mode="json"),
                "memory_context": memory_context.model_dump(mode="json"),
                "intent": "clarify", "questions": list(dict.fromkeys(decision.questions + memory_context.questions)),
                "keep_stage": TripStage.ACCEPTED.value if accepted else TripStage.COLLECTING.value,
                "memory_id": memory_id,
                "deferred_revision": deferred_revision,
            }

        if decision.intent == "revise":
            if not accepted:
                trip.stage = TripStage.FAILED
                trip.pending_action = _pending_action(
                    "error", "无法修改", "当前没有已确认的行程版本，不能执行局部修改。", {}
                )
                self._save_trip(trip, last_error="当前没有已确认的行程版本")
                return {"error": "当前没有已确认的行程版本", "error_code": "no_accepted_version"}
            revision = decision.revision
            scope = list(revision.scope_day_indexes) if revision else []
            if not scope:
                questions = (revision.questions if revision else []) or decision.questions or [
                    "请说明要修改哪一天（例如“只改第二天”）。"
                ]
                trip.stage = TripStage.ACCEPTED
                trip.pending_action = _pending_action(
                    "clarification",
                    "请补充修改范围",
                    "为避免改动未指定的日期，请说明修改哪一天。",
                    {"questions": questions, "requirements": decision.requirements.model_dump(mode="json")},
                )
                self._save_trip(trip)
                return {
                    "requirements": decision.requirements.model_dump(mode="json"),
                    "intent": "clarify",
                    "questions": questions,
                    "keep_stage": TripStage.ACCEPTED.value,
                    "memory_id": memory_id,
                    "deferred_revision": None,
                }
            self._save_trip(trip, stage=TripStage.PLANNING, pending_action=None)
            runtime.event(
                "coordinator",
                "revision_scope",
                f"局部修改范围：第 {[i + 1 for i in scope]} 天；其余日期与已订酒店冻结",
                payload={"scope": scope, "instruction": revision.instruction if revision else message},
            )
            if state.get("isolated_revision"):
                references = {key for day in accepted.days for item in day.items for key in item.evidence_ids}
                previous_evidence = [ev.model_dump(mode="json") for key in sorted(references)
                                     if (ev := self.repo.get_evidence(key)) and ev.trip_id == trip.id]
            else:
                previous_evidence = [ev.model_dump(mode="json") for ev in self.repo.list_evidence(trip.id)]
            return {
                "requirements": decision.requirements.model_dump(mode="json"),
                "intent": "revise",
                "memory_context": memory_context.model_dump(mode="json"),
                "deferred_revision": None,
                "scope": scope,
                "instruction": revision.instruction if revision else message,
                "base_version_id": accepted.id,
                "mode": "revision",
                "requirements_confirmed": True,
                "memory_id": memory_id,
                "questions": decision.questions,
                "evidence": previous_evidence,
            }

        missing = decision.requirements.required_missing()
        questions = [m.question for m in missing]
        if decision.intent == "clarify":
            questions.extend(decision.questions)
        questions = list(dict.fromkeys(q.strip() for q in questions if q.strip()))
        # 模型的 clarify 标签本身不是补问理由；只在有实际问题时等待用户。
        if questions:
            trip.stage = TripStage.COLLECTING
            trip.pending_action = _pending_action(
                "clarification",
                "还需要补充信息",
                "已识别已知信息，只追问缺少的部分。",
                {
                    "questions": questions,
                    "requirements": decision.requirements.model_dump(mode="json"),
                },
            )
            self._save_trip(trip)
            return {
                "requirements": decision.requirements.model_dump(mode="json"),
                "intent": "clarify",
                "questions": questions,
                "keep_stage": TripStage.COLLECTING.value,
                "memory_context": memory_context.model_dump(mode="json"),
                "memory_id": memory_id,
            }

        if trip.requirements_confirmed:
            self._save_trip(trip, stage=TripStage.PLANNING, pending_action=None)
            return {
                "requirements": decision.requirements.model_dump(mode="json"),
                "intent": "plan",
                "skip_gate": True,
                "memory_context": memory_context.model_dump(mode="json"),
                "requirements_confirmed": True,
                "memory_id": memory_id,
                "questions": decision.questions,
            }

        self._save_trip(trip, stage=TripStage.AWAITING_REQUIREMENTS, pending_action=None)
        return {
            "requirements": decision.requirements.model_dump(mode="json"),
            "intent": "plan",
            "skip_gate": False,
            "memory_context": memory_context.model_dump(mode="json"),
            "requirements_confirmed": False,
            "memory_id": memory_id,
            "questions": decision.questions,
        }

    def clarify_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        questions = state.get("questions") or []
        keep = state.get("keep_stage")
        if keep:
            stage = TripStage(keep)
        else:
            stage = TripStage.ACCEPTED if self.repo.get_accepted_version(trip.id) else TripStage.COLLECTING
        trip.stage = stage
        trip.pending_action = _pending_action(
            "clarification",
            "还需要补充信息",
            "请补充以下信息后继续。",
            {"questions": questions, "requirements": trip.requirements.model_dump(mode="json"),
             "deferred_revision": state.get("deferred_revision")},
        )
        self._save_trip(trip)
        runtime.event(
            "coordinator",
            "clarification",
            "等待用户补充：" + "；".join(questions[:4]),
            status="waiting",
            payload={"questions": questions},
        )
        return {"stage": stage.value}

    def requirements_gate_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        missing = req.required_missing()
        recommended = req.recommended_missing()
        consistency = [
            issue for issue in check_requirements(req)
            if issue.severity == Severity.ERROR and issue.code != "requirements_missing"
        ]
        payload = {
            "type": "requirements_confirmation",
            "title": "请确认旅行需求",
            "message": "确认后才会查询交通与资料；已知信息不会被重复询问。",
            "requirements": req.model_dump(mode="json"),
            "questions": [m.question for m in missing] + [issue.message for issue in consistency],
            "recommended_questions": [m.question for m in recommended],
        }
        trip.stage = TripStage.AWAITING_REQUIREMENTS
        trip.pending_action = _pending_action(
            "requirements_confirmation",
            "请确认旅行需求",
            payload["message"],
            {"requirements": payload["requirements"], "questions": payload["questions"]},
        )
        self._save_trip(trip)
        runtime.event(
            "coordinator",
            "interrupt",
            "展示结构化需求，等待用户确认",
            status="waiting",
            payload={"missing": [m.field for m in missing]},
        )
        decision = interrupt(payload)
        action = str((decision or {}).get("action") or "confirm")
        if action in {"cancel", "reject"}:
            self._save_trip(trip, stage=TripStage.CANCELLED, pending_action=None)
            runtime.event("coordinator", "decision", "用户取消需求确认", status="warning")
            return {"intent": "cancelled", "stage": TripStage.CANCELLED.value, "pending_cleared": True}
        if action in {"edit", "update"}:
            patch = (decision or {}).get("requirements_patch") or (decision or {}).get("requirements") or {}
            if not isinstance(patch, dict):
                patch = {}
            try:
                updated = apply_requirements_patch(req, patch)
            except AppError as exc:
                runtime.event("coordinator", "decision", f"需求编辑失败：{exc.message}", status="failed")
                return {
                    "intent": "clarify_missing",
                    "questions": [f"需求格式不合法：{exc.message}"],
                    "keep_stage": TripStage.COLLECTING.value,
                }
            trip.requirements = updated
            self._save_trip(trip)
            runtime.event(
                "coordinator",
                "decision",
                "用户修改了需求：" + ("、".join(sorted(patch.keys())) or "无字段"),
                payload={"patch": patch},
            )
            still_missing = updated.required_missing()
            if still_missing:
                trip.stage = TripStage.COLLECTING
                trip.pending_action = _pending_action(
                    "clarification",
                    "还需要补充信息",
                    "修改后仍有必填项缺失。",
                    {
                        "questions": [m.question for m in still_missing],
                        "requirements": updated.model_dump(mode="json"),
                    },
                )
                self._save_trip(trip)
                return {
                    "requirements": updated.model_dump(mode="json"),
                    "intent": "clarify_missing",
                    "questions": [m.question for m in still_missing],
                    "keep_stage": TripStage.COLLECTING.value,
                }
            trip.stage = TripStage.AWAITING_REQUIREMENTS
            self._save_trip(trip)
            return {
                "requirements": updated.model_dump(mode="json"),
                "intent": "reconfirm",
                "questions": [],
            }
        if missing or consistency:
            # 不允许在必填项缺失或日期/时间不自洽时确认
            questions = [m.question for m in missing] + [issue.message for issue in consistency]
            return {
                "requirements": req.model_dump(mode="json"),
                "intent": "clarify_missing",
                "questions": questions,
                "keep_stage": TripStage.COLLECTING.value,
            }
        # interrupt 恢复后再查，确保暂停期间新增的限制、删除或过期立即生效。
        memory_context = self._read_memory(req, trip, runtime, "coordinator")
        if memory_context.questions:
            return {
                "intent": "clarify_missing", "questions": memory_context.questions,
                "keep_stage": TripStage.COLLECTING.value,
                "memory_context": memory_context.model_dump(mode="json"),
            }
        self._save_trip(trip, requirements_confirmed=True, stage=TripStage.PLANNING, pending_action=None)
        runtime.event("coordinator", "decision", "用户确认需求，进入查询与规划", payload={"confirmed": True})
        return {
            "requirements": req.model_dump(mode="json"),
            "requirements_confirmed": True,
            "intent": "confirmed",
            "memory_context": memory_context.model_dump(mode="json"),
            "stage": TripStage.PLANNING.value,
        }

    def research_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        research_agent = ResearchAgent(self.settings, self.store, self._amap())
        research = research_agent.run(
            req, runtime, message=state.get("message", "")
        )
        # 有模型时按真正缺失的字段做一次有边界的工具补查；离线/未配置时保持确定性结果。
        react = research_agent.react_fill(req, runtime, research, LLMClient(self.settings, runtime))
        if react is not None and react.tool_calls:
            runtime.event("research", "react_summary", react.summary or "资料工具循环已完成",
                          status="ok" if react.status == "completed" else "warning",
                          payload={"status": react.status, "rounds": react.rounds,
                                   "tool_calls": react.tool_calls})
        self._save_trip(trip,requirements=req)
        for evidence in research.evidence:
            evidence.trip_id = trip.id
        self.repo.save_evidence(research.evidence)
        if not research.pois:
            message = "；".join(item.get("message", "") for item in research.failures[:3]) or "没有可用景点资料"
            trip.stage = TripStage.FAILED
            trip.pending_action = _pending_action(
                "error",
                "资料不足，无法规划",
                message,
                {"failures": research.failures},
            )
            self._save_trip(trip, last_error=message)
            runtime.event("research", "evidence", message, status="failed", payload={"failures": research.failures})
            return {
                "error": message,
                "error_code": "insufficient_evidence",
                "evidence": [e.model_dump(mode="json") for e in research.evidence],
                "pois": [],
                "stage": TripStage.FAILED.value,
            }
        runtime.event(
            "research",
            "evidence",
            f"收集到 {len(research.pois)} 个候选景点、{len(research.weather)} 天天气、{len(research.routes)} 条路线；警告 {len(research.warnings)} 条",
            payload={
                "pois": [poi.name for poi in research.pois],
                "warnings": research.warnings,
                "failures": research.failures,
                "document_evidence": len([e for e in research.evidence if e.kind == "document"]),
            },
        )
        merged_evidence: dict[str, dict[str, Any]] = {
            item["id"]: item for item in (state.get("evidence") or []) if isinstance(item, dict) and item.get("id")
        }
        for evidence in research.evidence:
            merged_evidence[evidence.id] = evidence.model_dump(mode="json")
        return {
            "evidence": list(merged_evidence.values()),
            "requirements": req.model_dump(mode="json"),
            "restaurants": [p.model_dump(mode="json") for p in research.restaurants],
            "hotels": [p.model_dump(mode="json") for p in research.hotels],
            "pois": [p.model_dump(mode="json") for p in research.pois],
            "weather": [w.model_dump(mode="json") for w in research.weather],
            "routes": research.routes,
            "research_warnings": research.warnings,
            "research_failures": research.failures,
            "stage": TripStage.PLANNING.value,
        }

    def transport_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        # 交通角色自己读一次记忆：只取 transport / mobility / accessibility 相关属性，
        # 并翻译成确定性筛选条件（不把"不坐夜班"当文案交给模型自觉）。
        memory_context = self._read_memory(req, trip, runtime, "transport")
        effects = interpret_effects(
            memory_context, req, conflicting_keys={conflict.key for conflict in memory_context.conflicts}
        )
        filter_report: list[dict] = []
        from app.tools.transport_freshness import locked_bundle, reuse_bundle
        base = self.repo.get_version(state["base_version_id"]) if state.get("mode") == "revision" and state.get("base_version_id") else None
        saved = state.get("saved_execution") or {}
        bundle = None
        if saved.get("transport") and not base:
            # 按依赖判断：本次条件变化不影响交通查询，复用当前方案的班次，只重新核验。
            bundle = reuse_bundle(self.settings, runtime, req, saved["transport"], effects.filters, filter_report)
        if bundle is None:
            bundle = locked_bundle(self.settings, runtime, req, state, base, effects.filters, filter_report)
        if bundle is None:
            bundle = TransportAgent(self.settings, runtime, self._amap()).plan(
                req, filters=effects.filters, report=filter_report
            )
        effects = apply_transport_report(effects, filter_report)
        if effects.applied:
            runtime.event(
                "transport",
                "memory_effect",
                f"记忆规则已转换 {sum(e.target != 'unapplied' for e in effects.applied)} 项；"
                f"未执行 {sum(e.target == 'unapplied' for e in effects.applied)} 项；"
                f"涉及排除/冲突班次 {len({code for e in effects.applied for code in e.removed})} 个",
                payload=effects.as_dict(),
            )
        for evidence in bundle.evidence:
            evidence.trip_id = trip.id
        self.repo.save_evidence(bundle.evidence)
        if bundle.outbound is None or bundle.inbound is None:
            from app.agents.transport import failure_presentation
            failure = failure_presentation(bundle)
            message = failure["message"]
            trip.stage = TripStage.COLLECTING if failure["type"]=="clarification" else TripStage.FAILED
            trip.pending_action = _pending_action(
                failure["type"],
                failure["title"],
                message,
                {
                    "failures": failure["failures"],
                    "questions": failure.get("questions",[]),
                    "outbound_rejected": [o.model_dump(mode="json") for o in bundle.outbound_plan.rejected[:6]],
                    "return_rejected": [o.model_dump(mode="json") for o in bundle.return_plan.rejected[:6]],
                    "suggestions": failure["suggestions"],
                },
            )
            self._save_trip(trip, last_error=None if failure["type"]=="clarification" else message)
            runtime.event("transport", "plan", message, status="waiting" if failure["type"]=="clarification" else "failed", payload={"failures": bundle.failures})
            return {
                "error": None if failure["type"]=="clarification" else message,
                "error_code": failure["type"],
                "outbound": None,
                "inbound": None,
                # 即使失败也要带上影响点：用户需要知道"是按你的限制筛完才没有方案"。
                "memory_effects": [effect.model_dump(mode="json") for effect in effects.applied],
                "stage": trip.stage.value,
            }
        if bundle.outbound.rejection_reasons or bundle.inbound.rejection_reasons:
            reasons = bundle.outbound.rejection_reasons + bundle.inbound.rejection_reasons
            message = "已购票/固定方案与时间窗冲突：" + "；".join(reasons)
            trip.stage = TripStage.FAILED
            trip.pending_action = _pending_action(
                "constraint_conflict", "已购票与时间窗冲突", message, {"reasons": reasons}
            )
            self._save_trip(trip, last_error=message)
            runtime.event("transport", "plan", message, status="failed")
            return {"error": message, "error_code": "purchased_ticket_conflict",
                    "memory_effects": [effect.model_dump(mode="json") for effect in effects.applied],
                    "stage": TripStage.FAILED.value}
        windows = {str(index): [start.isoformat(), end.isoformat()] for index, (start, end) in bundle.windows.items()}
        runtime.event(
            "transport",
            "plan",
            f"推荐去程 {bundle.outbound.segments[0].code}，返程 {bundle.inbound.segments[0].code}；"
            f"候选 {len(bundle.outbound_plan.options)}+{len(bundle.return_plan.options)} 个",
            payload={
                "outbound": bundle.outbound.model_dump(mode="json"),
                "inbound": bundle.inbound.model_dump(mode="json"),
                "windows": windows,
                "warnings": bundle.warnings,
                "fixture": bundle.outbound.fixture,
            },
        )
        existing_evidence = list(state.get("evidence") or [])
        result = {
            "evidence": existing_evidence + [e.model_dump(mode="json") for e in bundle.evidence],
            "outbound": bundle.outbound.model_dump(mode="json"),
            "inbound": bundle.inbound.model_dump(mode="json"),
            "transport_plans": {
                "outbound": bundle.outbound_plan.model_dump(mode="json"),
                "return": bundle.return_plan.model_dump(mode="json"),
            },
            "transport_warnings": bundle.warnings,
            "windows": windows,
            # 记忆影响点只保留"执行了什么、排除了什么"，正文留在数据库，
            # 避免把限制原文重复写进检查点与前端。
            "memory_effects": [effect.model_dump(mode="json") for effect in effects.applied],
            "stage": TripStage.PLANNING.value,
        }
        from app.domain.costing import accommodation_estimate
        lodging = accommodation_estimate(req, bundle.outbound, bundle.inbound)
        if base:
            from app.domain.hotel_quotes import itinerary_quote,quote_error
            locked_quote=itinerary_quote(base.days)
            if locked_quote:
                error=quote_error(locked_quote,req,bundle.outbound,bundle.inbound)
                if error:raise ConflictError(error,code='hotel_locked_quote_unavailable')
                lodging['amount']=locked_quote.total_price
                result['initial_hotel_quote']=locked_quote.model_dump(mode='json')
                references={identity for day in base.days for item in day.items if item.hotel_quote for identity in item.evidence_ids}
                for identity in references:
                    source=self.repo.get_evidence(identity)
                    if source and source.id not in {e['id'] for e in result['evidence']}:
                        result['evidence'].append(source.model_dump(mode='json'))
        hotel_search, hotel_search_error = None, None
        if (not self.settings.offline_demo and lodging['amount'] is None and not req.hotel.booked
                and not req.hotel.prepaid and self.settings.hotel_search_configured):
            from app.tools.hotel_quotes import hotel_quote_tool
            from app.domain.hotel_quotes import quote_error, quote_note, requirements_with_quoted_hotel
            from app.domain.models import HotelQuote
            if self.settings.hotel_quotes_provider == 'flyai':
                from app.tools.flyai import hotel_search_tool
                from app.tools.joint_planning import representative_area
                area=representative_area(req,state.get('pois') or [])
                call = runtime.invoke_tool('transport', hotel_search_tool(self.settings, req,
                    bundle.outbound, bundle.inbound, trip.id,near_poi=area.name if area else None), {})
                hotel_search = call.data if call.ok else None
                hotel_search_error = call.error_message if not call.ok else None
                quotes = [HotelQuote.model_validate(raw) for raw in hotel_search['quotes']] if hotel_search else []
                if hotel_search:
                    ev = Evidence(trip_id=trip.id, kind='hotel_search', title='飞猪酒店候选',
                        summary='酒店搜索结果；按搜索价、房间数和住宿晚数核算住宿费用',
                        source_name=hotel_search['source_name'], source_url='https://flyai.open.fliggy.com/',
                        fact_type=FactType.TOOL_FACT, retrieved_at=datetime.fromisoformat(hotel_search['retrieved_at']),
                        payload=hotel_search)
                    self.repo.save_evidence([ev])
                    result['evidence'].append(ev.model_dump(mode='json'))
            else:
                call = runtime.invoke_tool('transport', hotel_quote_tool(self.settings, req, bundle.outbound,
                    bundle.inbound, trip.id), {})
                quotes = [HotelQuote.model_validate(raw) for raw in call.data] if call.ok else []
            quotes = [q for q in quotes if not quote_error(q, req, bundle.outbound, bundle.inbound)]
            if quotes:
                from app.tools.joint_planning import select_lodging
                transport_agent = TransportAgent(self.settings, runtime, self._amap())
                selected = select_lodging(req, bundle, quotes, transport_agent.service, state.get('pois') or [])
                if selected:
                    quote, quoted_out, quoted_in, evaluation = selected
                    quote_req = requirements_with_quoted_hotel(req, quote)
                    ev = Evidence(trip_id=trip.id, kind='hotel_quote', title=quote.hotel_name,
                        summary=quote_note(quote), source_name=quote.source_name, source_url=quote.source_url,
                        fact_type=FactType.TOOL_FACT, retrieved_at=quote.retrieved_at, valid_until=quote.valid_until,
                        payload={'quote': quote.model_dump(mode='json'), 'joint_evaluation': evaluation})
                    bundle.outbound, bundle.inbound = quoted_out, quoted_in
                    transport_agent._refresh_evidence(bundle, quote_req, quoted_out, quoted_in)
                    for source in bundle.evidence:
                        source.trip_id = trip.id
                    self.repo.save_evidence([ev, *bundle.evidence])
                    from app.domain.rules import compute_playable_windows
                    result.update(initial_hotel_quote=quote.model_dump(mode='json'),
                        outbound=quoted_out.model_dump(mode='json'), inbound=quoted_in.model_dump(mode='json'),
                        windows={str(i): [a.isoformat(), b.isoformat()] for i, (a, b) in
                                 compute_playable_windows(req, quoted_out, quoted_in).items()},
                        evidence=existing_evidence + [e.model_dump(mode='json') for e in [ev, *bundle.evidence]])
                    lodging['amount'] = quote.total_price
        if not self.settings.offline_demo and lodging['amount'] is None:
            message = '住宿实时报价尚未取得，当前不能核算完整预算。交通查询结果已保留，不会使用固定房价代替。'
            if hotel_search and hotel_search['candidates']:
                message = '已查到飞猪酒店候选，但没有可用于本次核算且接驳可行的搜索价方案；请补充住宿费用或调整条件后重试。'
            trip.pending_action = _pending_action('hotel_quote_required', '需要补充住宿报价', message, {
                'code': 'hotel_quote_not_available', 'suggestions': [
                    '如果已有酒店报价或已订酒店，请填写本次全组住宿总价。',
                    '可配置酒店报价服务后保留现有条件重新查询；查询失败不会用估算房价替代。'],
                'hotel_search': hotel_search, 'hotel_search_error': hotel_search_error,
                'actions': ['edit_hotel', 'retry'], 'missing_costs': ['accommodation']})
            self._save_trip(trip, stage=TripStage.COLLECTING, last_error=None)
            runtime.event('transport', 'needs_input', message, status='waiting')
            result.update(requires_hotel_quote=True, stage=TripStage.COLLECTING.value)
        return result
    # ---------------------------------------------------------------- plan / validate
    def planner_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        if state.get('initial_hotel_quote'):
            from app.domain.models import HotelQuote
            from app.domain.hotel_quotes import quote_error, quote_note, requirements_with_quoted_hotel, same_quote
            quote = HotelQuote.model_validate(state['initial_hotel_quote'])
            error = quote_error(quote, req, TransportOption.model_validate(state['outbound']),
                                TransportOption.model_validate(state['inbound']))
            if error:
                raise ConflictError(error, code='hotel_quote_invalid')
            req = requirements_with_quoted_hotel(req, quote)
            req.hotel.total_price = quote.total_price
        # 规划及修复每次调用前读取最新版本，检查点只用于追溯，不作输入缓存。
        memory_context = self._read_memory(req, trip, runtime, "planner", state.get("instruction") or state.get("message", ""))
        if memory_context.questions:
            deferred = None
            if state.get("mode") == "revision":
                deferred = {"scope_day_indexes": state.get("scope") or [],
                            "instruction": state.get("instruction") or "",
                            "base_version_id": state.get("base_version_id")}
            return {"intent": "clarify", "questions": memory_context.questions,
                    "keep_stage": TripStage.ACCEPTED.value if state.get("mode") == "revision" else TripStage.COLLECTING.value,
                    "deferred_revision": deferred,
                    "memory_context": memory_context.model_dump(mode="json")}
        evidence = self._current_evidence(state)
        research = ResearchResult(
            restaurants=[PoiInfo.model_validate(item) for item in state.get("restaurants",[])],
            evidence=evidence,
            pois=[PoiInfo.model_validate(item) for item in state.get("pois", [])],
            weather=[WeatherDay.model_validate(item) for item in state.get("weather", [])],
            routes=state.get("routes") or {},
            failures=state.get("research_failures") or [],
            warnings=state.get("research_warnings") or [],
        )
        outbound = TransportOption.model_validate(state["outbound"])
        inbound = TransportOption.model_validate(state["inbound"])
        windows = self._windows_from_state(state)
        mode = state.get("mode", "initial")
        base_days = None
        if mode == "revision" and state.get("base_version_id"):
            base = self.repo.get_version(state["base_version_id"])
            if not base:
                raise NotFoundError("修改所基于的行程版本不存在")
            base_days = base.days
        planning_scope = state.get("scope") or []
        if state.get("repair_scope") and state.get("repair_base_days"):
            base_days = [DayPlan.model_validate(day) for day in state["repair_base_days"]]
            planning_scope = state["repair_scope"]
        planner = PlannerAgent(self.settings, self._llm(runtime))
        # 记忆限制翻译成"每天最多几个景点"这类结构化数字：模型拿数字，不靠自然语言推断。
        effects = interpret_effects(
            memory_context, req, conflicting_keys={conflict.key for conflict in memory_context.conflicts}
        )
        if effects.applied:
            runtime.event(
                "planner",
                "memory_effect",
                f"记忆规则已转换 {sum(e.target != 'unapplied' for e in effects.applied)} 项；"
                f"未执行 {sum(e.target == 'unapplied' for e in effects.applied)} 项"
                + (f"；每天景点上限 {effects.max_sights_per_day}" if effects.max_sights_per_day else ""),
                payload=effects.as_dict(),
            )
        from app.domain.planning_cache import reusable_budget_plan
        reusable = reusable_budget_plan(self.repo, (state.get('saved_execution') or {}).get('reuse_version_id'),
            req, outbound, inbound, research) if not state.get('repair_issues') else None
        if reusable:
            runtime.event('planner', 'cache_hit', '预算仍满足原方案，复用每日安排并重新计算和核验费用')
        result = reusable or planner.plan(
            req=req,
            research=research,
            outbound=outbound,
            inbound=inbound,
            windows=windows,
            base_days=base_days,
            scope_day_indexes=planning_scope,
            instruction=state.get("instruction") or "",
            runtime=runtime,
            previous_issues=state.get("repair_issues") or [],
            # 暂停期间用户可能删除或修改记忆；规划前重新读取，不能复用检查点中的旧快照。
            memory_context=memory_context.model_dump(mode="json"),
            max_sights_per_day=effects.max_sights_per_day,
            memory_effects=effects.as_dict(),
            current_request=state.get("message") or "",
            base_version_id=state.get("base_version_id"),
        )
        if not self.settings.offline_demo and not reusable:
            from app.tools.local_routes import enrich_local_routes
            existing_evidence = research.evidence_ids()
            enrich_local_routes(req, result.days, research, runtime, self._amap(), scope=planning_scope if base_days else None)
            self.repo.save_evidence([ev for ev in research.evidence if ev.id not in existing_evidence])
        if state.get('initial_hotel_quote'):
            refs = [e.id for e in research.evidence if e.kind == 'hotel_quote' and same_quote(e.payload.get('quote'), quote)]
            for day in result.days:
                for item in day.items:
                    if item.type.value == 'hotel' and not item.locked:
                        item.hotel_quote = quote
                        item.evidence_ids = list(dict.fromkeys([*item.evidence_ids, *refs]))
                        item.cost_note = quote_note(quote) + '；已在住宿预算单独计入'
        budget = build_budget(req, result.days, outbound, inbound)
        runtime.event(
            "planner",
            "draft",
            f"生成{('修改' if base_days else '')}草案：{len(result.days)} 天，"
            f"{sum(len(day.items) for day in result.days)} 个条目，预算 ¥{budget.total:.0f}",
            payload={
                "mode": result.mode,
                "summary": result.summary,
                "warnings": result.warnings,
                "budget": budget.model_dump(mode="json"),
                "days": [
                    {"date": day.date.isoformat(), "items": [item.title for item in day.items]}
                    for day in result.days
                ],
            },
        )
        return {
            "days": [day.model_dump(mode="json") for day in result.days],
            "routes": research.routes,
            "evidence": [item.model_dump(mode="json") for item in research.evidence],
            "pois": [item.model_dump(mode="json") for item in research.pois],
            "memory_context": memory_context.model_dump(mode="json"),
            "memory_effects": merge_effects(
                list(state.get("memory_effects") or []),
                [effect.model_dump(mode="json") for effect in effects.applied],
            ),
            "budget": budget.model_dump(mode="json"),
            "summary": result.summary,
            "generation_mode": result.mode,
            "repair_scope": [],
            "repair_base_days": [],
            "planner_warnings": result.warnings,
            "needs_repair": False,
            "unresolved": False,
        }

    def validator_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        days = [DayPlan.model_validate(item) for item in state.get("days", [])]
        if not days:
            raise AppError("规划 Agent 没有产出任何行程", code="empty_plan", status_code=502)
        from app.domain.hotel_quotes import itinerary_requirements
        req = itinerary_requirements(req, days)
        budget = BudgetBreakdown.model_validate(state["budget"])
        evidence = self._current_evidence(state)
        windows = self._windows_from_state(state)
        mode = state.get("mode", "initial")
        base_days = None
        if mode == "revision" and state.get("base_version_id"):
            base = self.repo.get_version(state["base_version_id"])
            base_days = base.days if base else None
        # 核验角色按自己的任务属性读取记忆：节奏/限制决定"每天景点上限"，
        # 这条规则必须由代码执行，否则模型超量也只能靠提示词自觉。
        validator_memory = self._read_memory(req, trip, runtime, "validator")
        validator_effects = interpret_effects(
            validator_memory, req,
            conflicting_keys={conflict.key for conflict in validator_memory.conflicts},
        )
        issues = ValidatorAgent(self.settings, self._llm(runtime)).validate(
            req=req,
            days=days,
            budget=budget,
            evidence=evidence,
            windows=windows,
            base_days=base_days,
            scope_day_indexes=state.get("scope") or [],
            runtime=runtime,
            max_sights_per_day=validator_effects.max_sights_per_day,
            memory_context=validator_memory.model_dump(mode="json"),
            memory_effects=validator_effects.as_dict(),
            current_request=state.get("message") or "",
            base_version_id=state.get("base_version_id"),
            # 接驳时长按本次实际查询的路线矩阵核对，不用模型自述的耗时。
            travel_times=state.get("routes") or {},
        )
        errors = unresolved_errors(issues)
        from app.domain.issues import describe_route, fingerprint_set, repair_target
        route = describe_route(issues)
        runtime.event(
            "validator",
            "validation",
            f"核验完成：{len(errors)} 个错误，{len(issues) - len(errors)} 个警告/提示",
            status="failed" if errors else "ok",
            payload={
                "issues": [issue.model_dump(mode="json") for issue in issues],
                "errors": len(errors),
                "route": route,
            },
        )

        def stop(kind: str, title: str, message: str, code: str) -> dict[str, Any]:
            """业务失败与工作流正常结束分开记录；这里统一退出自动返工。"""
            runtime.event("validator", "repair_stop", message, status="failed",
                          payload={"code": code, "route": route})
            trip.stage = TripStage.FAILED
            trip.pending_action = _pending_action(
                kind, title, message + "。已停止自动返工，等待用户决定。",
                {"issues": [issue.model_dump(mode="json") for issue in issues], "route": route},
            )
            self._save_trip(trip, last_error=message)
            return {
                "issues": [issue.model_dump(mode="json") for issue in issues],
                "needs_repair": False,
                "unresolved": True,
                "error": message,
                "error_code": code,
                "stage": TripStage.FAILED.value,
            }

        if errors:
            target = route["target"]
            prints = sorted(fingerprint_set(errors))
            history = [list(item) for item in (state.get("repair_fingerprints") or [])]
            repair_count = int(state.get("repair_count") or 0)
            if target == "user":
                return stop("needs_user_decision", "需要你确认或选择",
                            "以下问题需要你调整条件后才能继续：" +
                            "；".join(issue.message for issue in errors[:4]), "needs_user_decision")
            if (all(issue.code == 'budget_exceeded' for issue in errors)
                    and (state.get('budget_react') or {}).get('status') == 'needs_user_input'):
                return stop('needs_user_decision', '预算调整需要你选择',
                            '；'.join(issue.message for issue in errors[:4]) + '。' +
                            (state['budget_react'].get('summary') or '在原条件内未找到预算内方案'), 'needs_user_decision')
            if target == "none":
                return stop("evidence_insufficient", "证据不足，无法自动修复",
                            "缺少可用证据且没有可自动执行的修复动作：" +
                            "；".join(issue.message for issue in errors[:4]), "evidence_insufficient")
            if prints in history:
                return stop("unresolved_issues", "核验未通过",
                            "同一组问题在上一轮返工后没有发生变化：" +
                            "；".join(issue.message for issue in errors[:4]), "no_effective_repair")
            if repair_count < self.settings.max_validation_repairs:
                runtime.event(
                    "validator",
                    "repair_request",
                    f"发现 {len(errors)} 个可修复问题，路由到 {target}（第 {repair_count + 1} 轮，"
                    f"上限 {self.settings.max_validation_repairs}）",
                    status="warning",
                    payload={"issues": [issue.model_dump(mode="json") for issue in errors],
                             "route": route},
                )
                return {
                    "issues": [issue.model_dump(mode="json") for issue in issues],
                    "repair_issues": [issue.model_dump(mode="json") for issue in errors],
                    "repair_count": repair_count + 1,
                    "repair_target": target,
                    "repair_fingerprints": history + [prints],
                    "needs_repair": True,
                }
            return stop("unresolved_issues", "核验未通过",
                        "经过修复仍未解决：" + "；".join(issue.message for issue in errors[:4]),
                        "validation_failed")
        if mode == "revision" and not state.get("draft_edit"):
            return {
                "issues": [issue.model_dump(mode="json") for issue in issues],
                "needs_repair": False,
                "unresolved": False,
            }
        version = ItineraryVersion(
            trip_id=trip.id,
            version_number=self.repo.next_version_number(trip.id),
            status=VersionStatus.DRAFT,
            base_version_id=state.get('base_version_id') if state.get('draft_edit') else None,
            revision_scope=state.get('scope') or [] if state.get('draft_edit') else [],
            days=days,
            budget=budget,
            summary=state.get("summary") or "",
            prompt_version=self.settings.prompt_version,
            generation_mode=state.get("generation_mode") or "unknown",
            issues=issues,
            locked_item_ids=[item.id for day in days for item in day.items if item.locked],
            requirements_snapshot=req.model_dump(mode="json"),
        )
        from app.tools.transport_freshness import capture_snapshot
        version.transport_snapshot = capture_snapshot(self.repo, trip, version.days)
        self.repo.save_version(version)
        trip.stage = TripStage.AWAITING_PLAN
        self._save_trip(trip)
        return {
            "issues": [issue.model_dump(mode="json") for issue in issues],
            "needs_repair": False,
            "unresolved": False,
            "draft_version_id": version.id,
            "draft_requirements_changed": False,
            "transport_refresh_required": False,
        }

    # ---------------------------------------------------------------- repair
    def repair_node(self, state: TravelState) -> dict[str, Any]:
        """按问题责任模块返工；只有需要模型重写日程时才回到规划 Agent。"""
        target = state.get("repair_target")
        errors = state.get('repair_issues') or []
        if any(issue.get('code') == 'budget_exceeded' for issue in errors) and not self.settings.offline_demo:
            runtime = self._runtime(state)
            llm = self._llm(runtime)
            if llm.available:
                from app.agents.budget_repair import BudgetRepair
                trip = self._trip(state)
                req = self._req(state, trip)
                memory = self._read_memory(req, trip, runtime, 'planner')
                effects = interpret_effects(memory, req, conflicting_keys={c.key for c in memory.conflicts})
                return BudgetRepair(self.settings, runtime, req, state, self._amap(),
                    filters=effects.filters, max_sights=effects.max_sights_per_day).run(llm)
        if target == "transport":
            return self._repair_transport(state)
        if target == "research":
            return self._repair_research(state)
        return {"repair_target": "planner"}

    def _repair_scope(self, state: TravelState, indexes: list[int]) -> dict[str, Any]:
        runtime = self._runtime(state)
        base_id = state.get("base_version_id")
        if not base_id or not self.repo.get_version(base_id) or not state.get("days"):
            runtime.event("repair", "replan_scope", "没有可用基准版本，保留全量重排",
                          payload={"scope_day_indexes": [], "reason": "no_base_version"})
            return {"repair_scope": [], "repair_base_days": []}
        scope = sorted(set(indexes))
        if state.get("mode") == "revision" and state.get("scope") and not set(scope) <= set(state["scope"]):
            raise ConflictError("返工影响冻结日期，请明确扩大修改范围", code="transport_locked_conflict")
        runtime.event("repair", "replan_scope", "按受影响日期局部重排",
                      payload={"scope_day_indexes": scope, "base_version_id": base_id})
        return {"repair_scope": scope, "repair_base_days": state["days"]}

    def _repair_transport(self, state: TravelState) -> dict[str, Any]:
        """交通返工：先重新查询/补查末段接驳；日程没变时只替换系统条目。"""
        from app.tools.transport_freshness import business_terms
        from app.domain.models import TransportOption

        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        memory_context = self._read_memory(req, trip, runtime, "transport")
        effects = interpret_effects(
            memory_context, req, conflicting_keys={conflict.key for conflict in memory_context.conflicts}
        )
        report: list[dict] = []
        transport_agent = TransportAgent(self.settings, runtime, self._amap())
        bundle = transport_agent.plan(
            req, filters=effects.filters, report=report
        )
        effects = apply_transport_report(effects, report)
        if bundle.outbound is not None and bundle.inbound is not None and bundle.pending_checks:
            # 确定性补查仍缺证据时，交给有边界的工具循环决定是否再查这一条接驳。
            from app.domain.rules import compute_playable_windows
            refined_out = transport_agent.service.react_refine(bundle.outbound, req, self._llm(runtime))
            refined_in = transport_agent.service.react_refine(bundle.inbound, req, self._llm(runtime))
            if refined_out is not bundle.outbound or refined_in is not bundle.inbound:
                bundle.outbound, bundle.inbound = refined_out, refined_in
                bundle.windows = compute_playable_windows(req, refined_out, refined_in)
                bundle.pending_checks = [pending for option in (refined_out, refined_in)
                                         for pending in option.verification_pending
                                         if pending.get("severity") == "error"]
                transport_agent._refresh_evidence(bundle, req, refined_out, refined_in)
        for evidence in bundle.evidence:
            evidence.trip_id = trip.id
        self.repo.save_evidence(bundle.evidence)
        if bundle.outbound is None or bundle.inbound is None:
            from app.agents.transport import failure_presentation
            failure = failure_presentation(bundle)
            trip.stage = TripStage.FAILED
            trip.pending_action = _pending_action(
                "constraint_conflict", failure["title"], failure["message"],
                {"failures": failure["failures"], "repair": "transport"})
            self._save_trip(trip, last_error=failure["message"])
            return {"repair_target": "stop", "error": failure["message"],
                    "error_code": failure["type"], "stage": TripStage.FAILED.value}
        old_out = TransportOption.model_validate(state["outbound"])
        merged_evidence = {ev["id"]: ev for ev in state.get("evidence", [])}
        merged_evidence.update({ev.id: ev.model_dump(mode="json") for ev in bundle.evidence})
        old_in = TransportOption.model_validate(state["inbound"])
        new_out, new_in = bundle.outbound, bundle.inbound
        def changed(old, new):
            def steps(option):
                return [step.model_dump(mode="json", exclude={"evidence_id"}) for step in option.door_to_door]
            return business_terms(old) != business_terms(new) or steps(old) != steps(new)
        transport_changed = changed(old_out, new_out) or changed(old_in, new_in)
        windows = bundle.windows
        days = [DayPlan.model_validate(item) for item in state.get("days", [])]
        if transport_changed:
            affected = []
            for old, new, boundary in ((old_out, new_out, 0), (old_in, new_in, req.days - 1)):
                if changed(old, new):
                    affected.append(boundary)
                    affected.extend(day.day_index for day in days if any(old.evidence_id and old.evidence_id in item.evidence_ids for item in day.items))
            scope_update = self._repair_scope(state, affected)
            runtime.event("transport", "repair", "交通方案或门到门时间已变化，交由规划重排受影响日期",
                          status="warning",
                          payload={"outbound": new_out.label, "inbound": new_in.label})
            return {
                "repair_target": "planner",
                **scope_update,
                "outbound": new_out.model_dump(mode="json"),
                "inbound": new_in.model_dump(mode="json"),
                "windows": {str(index): [start.isoformat(), end.isoformat()]
                            for index, (start, end) in windows.items()},
                "evidence": list(merged_evidence.values()),
                "transport_plans": {"outbound": bundle.outbound_plan.model_dump(mode="json"),
                                    "return": bundle.return_plan.model_dump(mode="json")},
                "transport_warnings": bundle.warnings,
                "memory_effects": [effect.model_dump(mode="json") for effect in effects.applied],
            }
        # 业务条款没变：只替换系统条目并重新核验，不调用模型重写整份行程。
        planner = PlannerAgent(self.settings, None)
        patched: list[DayPlan] = []
        for day in days:
            window = windows.get(day.day_index)
            if window is None:
                patched.append(day)
                continue
            kept = [item for item in day.items if not (item.system and not item.locked)]
            system_items = planner._system_items(req, new_out, new_in, window, day.day_index, day.date)
            day.items = sorted(kept + system_items, key=lambda item: item.start)
            day.window_start, day.window_end = window
            patched.append(day)
        runtime.event("transport", "repair",
                      "末段接驳或报价依据已补充，业务条款未变，仅更新系统交通条目并重新核验",
                      status="ok")
        return {
            "repair_target": "revalidate",
            "days": [day.model_dump(mode="json") for day in patched],
            "outbound": new_out.model_dump(mode="json"),
            "inbound": new_in.model_dump(mode="json"),
            "windows": {str(index): [start.isoformat(), end.isoformat()]
                        for index, (start, end) in windows.items()},
            "evidence": list(merged_evidence.values()),
            "transport_plans": {"outbound": bundle.outbound_plan.model_dump(mode="json"),
                                "return": bundle.return_plan.model_dump(mode="json")},
            "transport_warnings": bundle.warnings,
            "memory_effects": [effect.model_dump(mode="json") for effect in effects.applied],
        }

    def _repair_research(self, state: TravelState) -> dict[str, Any]:
        """资料返工：绕过缓存补查景点资料；事实没变时不重排日程。"""
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        research_agent = ResearchAgent(self.settings, self.store, self._amap())
        research = research_agent.run(
            req, runtime, message=state.get("message", ""), refresh_places=True
        )
        # 资料返工同样允许一次有边界的补查，而不是反复用同一份缓存。
        react = research_agent.react_fill(req, runtime, research, self._llm(runtime))
        for evidence in research.evidence:
            evidence.trip_id = trip.id
        self.repo.save_evidence(research.evidence)

        def key(poi) -> tuple:
            import json
            def facts(value):
                if isinstance(value, dict):
                    return {k: facts(v) for k, v in value.items() if k not in {"id", "evidence_id", "retrieved_at"}}
                if isinstance(value, list):
                    return [facts(v) for v in value]
                return value
            return (poi.name, json.dumps(facts(poi.model_dump(mode="json")), sort_keys=True, ensure_ascii=False))

        before = sorted(key(PoiInfo.model_validate(item)) for item in state.get("pois", []))
        after = sorted(key(poi) for poi in research.pois)
        changed = before != after
        runtime.event("research", "repair",
                      "已重新查询景点/餐饮/酒店资料" + ("，事实发生变化，需要重排日程" if changed else "，事实未变化"),
                      status="warning" if changed else "ok")
        merged: dict[str, dict[str, Any]] = {
            item["id"]: item for item in (state.get("evidence") or []) if isinstance(item, dict) and item.get("id")
        }
        for evidence in research.evidence:
            merged[evidence.id] = evidence.model_dump(mode="json")
        result = {
            "repair_target": "planner" if changed else "revalidate",
            "evidence": list(merged.values()),
            "pois": [poi.model_dump(mode="json") for poi in research.pois],
            "restaurants": [poi.model_dump(mode="json") for poi in research.restaurants],
            "hotels": [poi.model_dump(mode="json") for poi in research.hotels],
            "research_warnings": research.warnings,
            "research_failures": research.failures,
        }
        if changed:
            result["repair_issues"] = list(state.get("repair_issues") or [])
            old_pois = [PoiInfo.model_validate(item) for item in state.get("pois", [])]
            current = {poi.name: key(poi) for poi in research.pois}
            changed_refs = {poi.evidence_id for poi in old_pois if current.get(poi.name) != key(poi)}
            affected = [day["day_index"] for day in state.get("days", [])
                        if any(changed_refs.intersection(item.get("evidence_ids", [])) for item in day.get("items", []))]
            if affected:
                result.update(self._repair_scope(state, affected))
            else:
                result["repair_target"] = "revalidate"
        return result

    def plan_gate_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        version_id = state.get("draft_version_id")
        version = self.repo.get_version(version_id) if version_id else None
        if not version:
            raise NotFoundError("待确认的行程草案不存在")
        payload = {
            "type": "plan_confirmation",
            "title": "请确认行程草案",
            "message": "接受后才会成为正式版本；取消不会保存为正式行程。",
            "version_id": version.id,
            "version_number": version.version_number,
            "days": [day.model_dump(mode="json") for day in version.days],
            "budget": version.budget.model_dump(mode="json"),
            "issues": [issue.model_dump(mode="json") for issue in version.issues],
            "summary": version.summary,
        }
        trip.stage = TripStage.AWAITING_PLAN
        trip.pending_action = _pending_action(
            "plan_confirmation",
            "请确认行程草案",
            payload["message"],
            {
                "version_id": version.id,
                "days": payload["days"],
                "budget": payload["budget"],
                "issues": payload["issues"],
            },
        )
        self._save_trip(trip)
        runtime.event("validator", "interrupt", "草案核验通过，等待用户接受或取消", status="waiting")
        decision = interrupt(payload)
        action = str((decision or {}).get("action") or "accept")
        if action == "edit":
            # 旧草案退役后才生成替代草案；复用同一个图与范围/锁定项校验，不产生正式版本。
            req = self._req(state, trip)
            updated = apply_requirements_patch(req, (decision or {}).get("requirements_patch") or {})
            changed = updated != req
            scope = sorted(set((decision or {}).get("scope_day_indexes") or []))
            if not changed and (not scope or any(type(index) is not int or not 0 <= index < req.days for index in scope)):
                raise ConflictError("请说明有效的草案修改日期")
            self.repo.set_version_status(version.id, VersionStatus.REJECTED)
            trip.requirements = updated
            self._save_trip(trip, requirements_confirmed=not changed, stage=TripStage.PLANNING, pending_action=None)
            runtime.event("planner", "draft_edit", "按对话修改草案，完成后重新等待接受",
                          payload={"base_version_id": version.id, "scope": scope, "requirements_changed": changed})
            return {"requirements": updated.model_dump(mode="json"), "requirements_confirmed": not changed,
                "mode": "initial" if changed else "revision", "draft_edit": not changed,
                "draft_requirements_changed": changed, "base_version_id": None if changed else version.id,
                "scope": [] if changed else scope, "instruction": (decision or {}).get("instruction") or "",
                "message": (decision or {}).get("instruction") or "", "draft_version_id": None,
                "repair_count": 0, "repair_issues": [], "repair_target": "", "repair_fingerprints": [],
                "repair_scope": [], "repair_base_days": [], "budget_react": {},
                "needs_repair": False, "unresolved": False,
                "transport_refresh_required": False}
        if action in {"cancel", "reject"}:
            self.repo.set_version_status(version.id, VersionStatus.REJECTED)
            trip.stage = TripStage.PLANNING
            trip.pending_action = None
            self._save_trip(trip, last_error=None)
            runtime.event("system", "decision", "用户取消行程草案，未保存为正式版本", status="warning")
            return {"outcome": {"action": "cancelled", "version_id": version.id}, "stage": TripStage.PLANNING.value,
                    "transport_refresh_required": False}
        from app.tools.transport_freshness import capture_snapshot, refresh_selected
        if version.transport_snapshot and version.transport_snapshot != capture_snapshot(self.repo, trip, version.days):
            raise ConflictError("草案的交通证据或需求已变化，请重新规划", code="transport_snapshot_changed")
        refreshed = refresh_selected(self.settings, runtime, self._req(state, trip), state)
        if refreshed["changed"]:
            self.repo.set_version_status(version.id, VersionStatus.REJECTED)
            runtime.event("transport", "quote_changed", "交通报价条件变化，重新生成草案并等待确认", status="warning")
            return {**{key: value for key, value in refreshed.items() if key != "changed"},
                    "transport_refresh_required": True, "draft_version_id": None, "repair_count": 0,
                    "budget_react": {}}
        state = {**state, **{key: value for key, value in refreshed.items() if key != "changed"}}
        version.transport_snapshot = capture_snapshot(self.repo, trip, version.days)
        self._guard_public_accept(trip, version.days, state)
        self.repo.accept_version(trip.id, version)
        fresh = self.repo.get_trip(trip.id)
        if fresh:
            self._save_trip(fresh, stage=TripStage.ACCEPTED, pending_action=None, last_error=None)
        runtime.event(
            "system",
            "decision",
            f"用户接受行程，正式版本 v{version.version_number} 已保存",
            payload={"version_id": version.id, "version_number": version.version_number},
        )
        return {
            "outcome": {"action": "accepted", "version_id": version.id, "version_number": version.version_number},
            **{key: value for key, value in refreshed.items() if key != "changed"},
            "stage": TripStage.ACCEPTED.value,
            "transport_refresh_required": False,
        }

    def proposal_builder_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        req = self._req(state, trip)
        base_id = state.get("base_version_id")
        base = self.repo.get_version(base_id) if base_id else None
        if not base:
            raise NotFoundError("修改所基于的行程版本不存在")
        if trip.accepted_version_id != base.id:
            message = "提案基于的正式版本已经变化，不能生成修改提案"
            trip.stage = TripStage.ACCEPTED
            trip.pending_action = _pending_action("version_conflict", "版本冲突", message, {})
            self._save_trip(trip, last_error=message)
            return {"error": message, "error_code": "version_conflict", "stage": TripStage.ACCEPTED.value}
        full_days = [DayPlan.model_validate(item) for item in state.get("days", [])]
        scope = list(state.get("scope") or [])
        outbound = TransportOption.model_validate(state["outbound"])
        inbound = TransportOption.model_validate(state["inbound"])
        budget = build_budget(req, full_days, outbound, inbound)
        diff = diff_days(base.days, full_days, scope)
        target_days = [day for day in full_days if day.day_index in set(scope)]
        issues = [ValidationIssue.model_validate(item) for item in state.get("issues", [])]
        proposal = ChangeProposal(
            trip_id=trip.id,
            base_version_id=base.id,
            base_version_number=base.version_number,
            scope_day_indexes=scope,
            instruction=state.get("instruction") or "",
            days=target_days,
            diff=diff,
            budget=budget,
            status=ProposalStatus.PENDING,
            issues=issues,
            summary=state.get("summary") or "",
            prompt_version=self.settings.prompt_version,
            generation_mode=state.get("generation_mode") or "unknown",
            requirements_snapshot=req.model_dump(mode="json"),
        )
        from app.tools.transport_freshness import capture_snapshot
        proposal.transport_snapshot = capture_snapshot(self.repo, trip, full_days)
        if state.get("isolated_revision"):
            proposal.collaboration_session_id = state["run_id"]
        self.repo.save_proposal(proposal)
        trip.stage = TripStage.AWAITING_PROPOSAL
        self._save_trip(trip)
        runtime.event(
            "planner",
            "proposal",
            f"生成修改提案：范围第 {[i + 1 for i in scope]} 天，"
            f"新增 {diff.added_count}、删除 {diff.removed_count}、修改 {diff.modified_count}，费用变化 ¥{diff.cost_delta:+.0f}",
            payload={"proposal": proposal.model_dump(mode="json")},
        )
        return {"proposal_id": proposal.id, "stage": TripStage.AWAITING_PROPOSAL.value}

    def proposal_gate_node(self, state: TravelState) -> dict[str, Any]:
        trip = self._trip(state)
        runtime = self._runtime(state)
        proposal = self.repo.get_proposal(state.get("proposal_id") or "")
        if not proposal:
            raise NotFoundError("待确认的修改提案不存在")
        base = self.repo.get_version(proposal.base_version_id)
        if not base:
            raise NotFoundError("提案所基于的版本不存在")
        payload = {
            "type": "proposal_confirmation",
            "title": "请确认修改提案",
            "message": "只展示差异；接受后生成新版本，取消则保留原行程。",
            "proposal_id": proposal.id,
            "base_version_id": proposal.base_version_id,
            "base_version_number": proposal.base_version_number,
            "scope_day_indexes": proposal.scope_day_indexes,
            "diff": proposal.diff.model_dump(mode="json"),
            "days": [day.model_dump(mode="json") for day in proposal.days],
            "budget": proposal.budget.model_dump(mode="json"),
            "issues": [issue.model_dump(mode="json") for issue in proposal.issues],
        }
        trip.stage = TripStage.AWAITING_PROPOSAL
        trip.pending_action = _pending_action(
            "proposal_confirmation",
            "请确认修改提案",
            payload["message"],
            {
                "proposal_id": proposal.id,
                "base_version_id": proposal.base_version_id,
                "diff": payload["diff"],
                "days": payload["days"],
                "budget": payload["budget"],
                "issues": payload["issues"],
            },
        )
        self._save_trip(trip)
        runtime.event("validator", "interrupt", "修改提案核验通过，等待用户确认", status="waiting")
        decision = interrupt(payload)
        action = str((decision or {}).get("action") or "accept")
        if action in {"cancel", "reject"}:
            self.repo.set_proposal_status(proposal.id, ProposalStatus.CANCELLED)
            fresh = self.repo.get_trip(trip.id)
            if fresh:
                self._save_trip(fresh, stage=TripStage.ACCEPTED, pending_action=None, last_error=None)
            runtime.event("system", "decision", "用户取消修改提案，保留原行程", status="warning")
            return {"outcome": {"action": "cancelled", "proposal_id": proposal.id}, "stage": TripStage.ACCEPTED.value}
        proposal = self.repo.get_proposal(proposal.id) or proposal
        base = self.repo.get_version(proposal.base_version_id)
        current = self.repo.get_trip(trip.id)
        if not base or not current or current.accepted_version_id != base.id:
            self.repo.set_proposal_status(proposal.id, ProposalStatus.CONFLICT)
            fresh = self.repo.get_trip(trip.id)
            if fresh:
                self._save_trip(
                    fresh,
                    stage=TripStage.ACCEPTED,
                    pending_action=_pending_action(
                        "version_conflict",
                        "版本冲突",
                        "提案基于旧版本，未覆盖当前正式行程。",
                        {"proposal_id": proposal.id, "base_version_id": proposal.base_version_id},
                    ),
                    last_error="版本冲突：提案基于旧版本",
                )
            runtime.event("system", "error", "旧提案提交被拒绝：当前正式版本已变化", status="failed")
            return {"outcome": {"action": "conflict", "proposal_id": proposal.id}, "stage": TripStage.ACCEPTED.value}
        full_days = proposal.to_full_itinerary(base)
        from app.tools.transport_freshness import capture_snapshot, refresh_selected
        if proposal.transport_snapshot and proposal.transport_snapshot != capture_snapshot(self.repo, trip, full_days):
            raise ConflictError("提案依赖的交通证据已变化，请重新核验", code="transport_snapshot_changed")
        refreshed = refresh_selected(self.settings, runtime, self._req(state, trip), state, days=full_days)
        if refreshed["changed"]:
            # 局部修改不能借报价变化擅自改动冻结交通或未授权日期，要求重新提出明确修改。
            raise ConflictError("交通报价变化，原局部提案未提交；请重新核验交通并生成修改提案", code="transport_quote_changed")
        state = {**state, **{key: value for key, value in refreshed.items() if key != "changed"}}
        self._guard_public_accept(trip, full_days, state)
        req = self._req(state, trip)
        outbound = TransportOption.model_validate(state["outbound"])
        inbound = TransportOption.model_validate(state["inbound"])
        budget = build_budget(req, full_days, outbound, inbound)
        version = ItineraryVersion(
            trip_id=trip.id,
            version_number=self.repo.next_version_number(trip.id),
            status=VersionStatus.DRAFT,
            days=full_days,
            budget=budget,
            summary=proposal.summary,
            base_version_id=base.id,
            prompt_version=proposal.prompt_version,
            generation_mode=proposal.generation_mode,
            issues=proposal.issues,
            revision_scope=proposal.scope_day_indexes,
        )
        version.transport_snapshot = capture_snapshot(self.repo, trip, full_days)
        self.repo.save_version(version)
        ok, message = self.repo.commit_proposal(
            trip_id=trip.id,
            proposal=proposal,
            new_version=version,
            expected_accepted_version_id=base.id,
        )
        fresh = self.repo.get_trip(trip.id)
        if not ok:
            if fresh:
                self._save_trip(
                    fresh,
                    stage=TripStage.ACCEPTED,
                    pending_action=_pending_action("version_conflict", "版本冲突", message, {}),
                    last_error=message,
                )
            runtime.event("system", "error", message, status="failed")
            return {"outcome": {"action": "conflict", "proposal_id": proposal.id}, "stage": TripStage.ACCEPTED.value}
        if fresh:
            self._save_trip(fresh, stage=TripStage.ACCEPTED, pending_action=None, last_error=None)
        runtime.event(
            "system",
            "decision",
            f"用户接受修改，生成正式版本 v{version.version_number}",
            payload={"version_id": version.id, "proposal_id": proposal.id},
        )
        return {
            "outcome": {
                "action": "accepted",
                "proposal_id": proposal.id,
                "version_id": version.id,
                "version_number": version.version_number,
            },
            "stage": TripStage.ACCEPTED.value,
        }

    # ---------------------------------------------------------------- routing
    def _route_coordinator(self, state: TravelState) -> str:
        if state.get("error"):
            return "end"
        if state.get("intent") == "revise":
            return "research"
        if state.get("intent") == "clarify":
            return "clarify"
        if state.get("skip_gate"):
            return "research"
        return "gate"

    def _route_gate(self, state: TravelState) -> str:
        intent = state.get("intent")
        if intent == "confirmed":
            return "research"
        if intent == "reconfirm":
            return "gate"
        if intent == "clarify_missing":
            return "clarify"
        return "end"

    def _route_research(self, state: TravelState) -> str:
        return "end" if state.get("error") else "transport"

    def _route_transport(self, state: TravelState) -> str:
        return "end" if state.get("error") or state.get("requires_hotel_quote") or not state.get("outbound") or not state.get("inbound") else "planner"

    def _route_validator(self, state: TravelState) -> str:
        if state.get("needs_repair"):
            if state.get('repair_issues') and all(i.get('code') == 'budget_exceeded' for i in state['repair_issues']):
                return 'repair'
            # 只有规划负责的问题直接回规划；其他责任模块先走自己的修复动作。
            return "planner" if state.get("repair_target") in (None, "planner") else "repair"
        if state.get("unresolved") or state.get("error"):
            return "end"
        if state.get("mode") == "revision" and not state.get("draft_edit"):
            return "proposal_builder"
        return "plan_gate"

    def _route_repair(self, state: TravelState) -> str:
        target = state.get("repair_target")
        if target == "stop":
            return "end"
        if target == "revalidate":
            return "validator"
        return "planner"

    def _route_plan_gate(self, state: TravelState) -> str:
        """对话修改复用原确认门：条件变化重新确认，指定日期修改重新规划，接受后结束。"""
        if state.get("draft_requirements_changed"):
            return "requirements_gate"
        if state.get("transport_refresh_required") or (state.get("draft_edit") and not state.get("draft_version_id")):
            return "planner"
        return "end"

    def _build_graph(self):
        """装配角色节点与业务控制节点，正式状态只由工作流管理。

        主链按协调、资料、交通、规划、核验执行；确认门负责暂停/恢复，核验后的
        有限返工由条件边控制。Agent 不互相递归调用，也不直接决定接受新版本。
        """
        # 启动时统一检查所有角色任务的提示词，不等用户点击规划后才发现资产缺失。
        for definition in AGENTS.values():
            for task in definition.prompt_tasks:
                load_prompt(task, self.settings.prompt_version)

        builder = StateGraph(TravelState)
        # 角色处理器均绑定到当前工作流实例；目录只存静态契约，不共享用户上下文。
        handlers = {
            "coordinator": self.coordinator_node, "research": self.research_node,
            "transport": self.transport_node, "planner": self.planner_node, "validator": self.validator_node,
        }
        for role, handler in handlers.items():
            get_agent_definition(role)
            builder.add_node(role, self._managed_node(handler))

        # 以下是确定性的业务控制节点，不是额外 Agent，也不会隐式产生模型调用。
        for name, handler in {
            "clarify": self.clarify_node, "requirements_gate": self.requirements_gate_node,
            "repair": self.repair_node, "plan_gate": self.plan_gate_node,
            "proposal_builder": self.proposal_builder_node, "proposal_gate": self.proposal_gate_node,
        }.items():
            builder.add_node(name, self._managed_node(handler))
        builder.set_entry_point("coordinator")
        builder.add_conditional_edges(
            "coordinator",
            self._route_coordinator,
            {"research": "research", "clarify": "clarify", "gate": "requirements_gate", "end": END},
        )
        builder.add_conditional_edges(
            "requirements_gate",
            self._route_gate,
            {
                "research": "research",
                "gate": "requirements_gate",
                "clarify": "clarify",
                "end": END,
            },
        )
        builder.add_edge("clarify", END)
        builder.add_conditional_edges(
            "research",
            self._route_research,
            {"transport": "transport", "end": END},
        )
        builder.add_conditional_edges(
            "transport",
            self._route_transport,
            {"planner": "planner", "end": END},
        )
        # 新出现的限制或条件缺失先询问，不能带着冲突继续生成或验收草案。
        builder.add_conditional_edges("planner", lambda state: "clarify" if state.get("intent") == "clarify" else "validator",
                                      {"clarify": "clarify", "validator": "validator"})
        builder.add_conditional_edges(
            "validator",
            self._route_validator,
            {
                "planner": "planner",
                "repair": "repair",
                "plan_gate": "plan_gate",
                "proposal_builder": "proposal_builder",
                "end": END,
            },
        )
        builder.add_conditional_edges("repair", self._route_repair,
                                      {"planner": "planner", "validator": "validator", "end": END})
        builder.add_conditional_edges("plan_gate", self._route_plan_gate,
                                      {"planner": "planner", "requirements_gate": "requirements_gate", "end": END})
        builder.add_edge("proposal_builder", "proposal_gate")
        builder.add_edge("proposal_gate", END)
        return builder.compile(checkpointer=self.saver)

    @staticmethod
    def _managed_node(handler):
        from functools import wraps

        @wraps(handler)
        def run(state):
            from app.workflow.task_lease import current_lease
            from app.workflow.telemetry import event, node_scope, run_scope
            from time import perf_counter
            lease = current_lease()
            if lease is None:
                return handler(state)
            lease.effect()
            node = handler.__name__.removesuffix("_node")
            node_token, run_token = node_scope.set(node), run_scope.set(state.get("run_id"))
            started = perf_counter()
            event("agent", "node_started", name=node)
            outcome = "ok"
            try:
                result = handler(state)
                lease.check()
                return {**result, "execution_task_id": lease.task_id, "effect_watermark": lease.effects()}
            except BaseException as exc:
                from langgraph.errors import GraphInterrupt
                outcome = "waiting" if isinstance(exc, GraphInterrupt) else "failed"
                raise
            finally:
                event("agent", "node_finished", name=node, outcome=outcome,
                      duration=round((perf_counter()-started)*1000))
                run_scope.reset(run_token)
                node_scope.reset(node_token)
        return run

    # ---------------------------------------------------------------- runner
    def _guard_public_accept(self, trip, days, state):
        """人工确认暂停期间来源仍可能变化，正式保存前再次核验，不把旧草案升级为新事实。"""
        from app.context.history import evidence_expired
        from app.memory.snapshot import context_available
        # 延续既有确认边界，仅补来源/条件复核，不在这里再实现规划或记忆检索算法。
        if state.get("requirements") and state["requirements"] != trip.requirements.model_dump(mode="json"):
            raise ConflictError("旅行条件已变化，请重新核验草案后确认")
        if not context_available(self.repo, trip.id, state.get("memory_context") or {}):
            raise ConflictError("记忆限制已变化或到期，请重新核验草案后确认")
        for identity in {identity for day in days for item in day.items for identity in item.evidence_ids}:
            source = self.repo.get_evidence(identity)
            if not source or source.payload.get("source_unavailable") or evidence_expired(source):
                raise ConflictError("行程依赖的资料已撤回、变更或过期，请重新核验后确认")
        from app.places.planning import validate_public_places
        issues, _ = validate_public_places(self._req(state, trip), days, self.repo.list_evidence(trip.id), self.repo.db, trip_id=trip.id)
        errors = [item for item in issues if item.severity == Severity.ERROR]
        if errors:
            raise ConflictError("公共景点事实已变化或安排不符合当前规则，请重新规划后确认", details=[item.model_dump(mode="json") for item in errors])

    def _current_evidence(self, state: TravelState) -> list[Evidence]:
        """恢复工作流时重新核对资料版本，避免删除或编辑前的正文从检查点回流。"""
        result = []
        from app.context.history import evidence_expired
        for item in state.get("evidence", []):
            # 检查点只提供 ID；同 ID 工具证据可能已刷新或到期，正文必须回读当前仓储。
            evidence = self.repo.get_evidence(item["id"])
            if evidence and evidence.trip_id == state["trip_id"] and not evidence.payload.get("source_unavailable") and not evidence_expired(evidence):
                result.append(evidence)
        return result

    def _config(self, trip_id: str, *, thread_id=None) -> dict[str, Any]:
        self.repo.require_trip(trip_id)
        return {"configurable": {"thread_id": thread_id or trip_id}, "recursion_limit": 80}

    def _pending(self, trip_id: str) -> dict[str, Any] | None:
        snapshot = self.graph.get_state(self._config(trip_id))
        for task in snapshot.tasks:
            for item in task.interrupts:
                value = item.value
                return value if isinstance(value, dict) else {"type": "unknown", "value": value}
        return None

    def get_pending(self, trip_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._pending(trip_id)

    def get_state(self, trip_id: str) -> dict[str, Any]:
        with self._lock:
            # 摘要不保存进检查点；恢复/读取时先使过时派生记录失效，后续模型重新组装当前资料。
            from app.context.summary import HistoryContext
            HistoryContext(RunContext(self.repo, trip_id, "")).invalidate_stale()
            state = dict(self.graph.get_state(self._config(trip_id)).values or {})
            if "evidence" in state:
                state["evidence"] = [item.model_dump(mode="json") for item in self._current_evidence(state)]
                current_ids = {item["id"] for item in state["evidence"]}
                for poi in state.get("pois", []):
                    if isinstance(poi, dict) and poi.get("public_place_id"):
                        # HTTP 状态读取也不能通过派生的按日缓存返回已撤回的价格/开放结论。
                        poi["public_days"] = {day: data if data.get("evidence_id") in current_ids else {"source_unavailable": True}
                                              for day, data in poi.get("public_days", {}).items()}
            return state

    def _base_state(self, trip: Trip, run_id: str, message: str) -> TravelState:
        return {
            "trip_id": trip.id,
            "run_id": run_id,
            "message": message,
            "mode": "initial",
            "stage": trip.stage.value,
            "requirements": trip.requirements.model_dump(mode="json"),
            "requirements_confirmed": trip.requirements_confirmed,
            "saved_execution": None,
            "isolated_revision": False,
            "execution_task_id": None,
            "effect_watermark": 0,
            "memory_context": {},
            # 澄清不是 interrupt，新一轮运行从数据库待处理信息恢复原局部任务。
            "deferred_revision": ((trip.pending_action or {}).get("data") or {}).get("deferred_revision")
                if (trip.pending_action or {}).get("type") == "clarification" else None,
            "intent": "",
            "questions": [],
            "keep_stage": "",
            "skip_gate": False,
            "base_version_id": None,
            "scope": [],
            "instruction": "",
            "revision": None,
            "evidence": [],
            "pois": [],
            "restaurants": [],
            "hotels": [],
            "weather": [],
            "routes": {},
            "research_warnings": [],
            "research_failures": [],
            "outbound": None,
            "inbound": None,
            "requires_hotel_quote": False,
            "transport_plans": {},
            "transport_warnings": [],
            "transport_refresh_required": False,
            "windows": {},
            "days": [],
            "budget": {},
            "summary": "",
            "generation_mode": "",
            "planner_warnings": [],
            "issues": [],
            "repair_issues": [],
            "repair_count": 0,
            "repair_target": "",
            "budget_react": {},
            "initial_hotel_quote": None,
            "repair_scope": [],
            "repair_base_days": [],
            "repair_fingerprints": [],
            "needs_repair": False,
            "unresolved": False,
            "draft_version_id": None,
            "draft_edit": False,
            "draft_requirements_changed": False,
            "proposal_id": None,
            "memory_id": None,
            "memory_effects": [],
            "outcome": {},
            "error": None,
            "error_code": None,
        }

    def start_isolated_revision(self, trip_id, base_id, scope, instruction, task_id, *, recovery=None):
        from app.workflow.revision_scope import revision_scope

        trip = self.repo.require_trip(trip_id)
        base = self.repo.get_version(base_id)
        if not base or base.trip_id != trip_id or not set(scope) <= {day.day_index for day in base.days} or not scope:
            raise ConflictError("提案基准或修改日期不再有效")
        if not base.requirements_snapshot:
            raise ConflictError("正式版本缺少条件快照，请先保存一份新版本")
        trip.requirements = TripRequirements.model_validate(base.requirements_snapshot)
        trip.accepted_version_id = base_id
        trip.stage = TripStage.ACCEPTED
        trip.pending_action = trip.last_error = None
        trip.requirements_confirmed = True
        trip.last_run_id = task_id
        with revision_scope(trip):
            if recovery:
                result = self.recover_execution(trip_id, recovery, isolated=True)
            else:
                self.repo.create_run(task_id, trip_id, "offline_demo" if self.settings.offline_demo else "real",
                                     self.settings.prompt_version)
                config = self._config(trip_id, thread_id=task_id)
                state = self._base_state(trip, task_id, instruction)
                state.update(isolated_revision=True, saved_execution={"scope": scope, "instruction": instruction})
                result = self._execute_graph(trip, task_id, state, None, config=config, isolated=True)
            if (result.pending or {}).get("type") != "proposal_confirmation":
                raise ConflictError((result.trip.pending_action or {}).get("message") or "提案未通过核验")
            proposal = self.repo.get_proposal(result.pending["proposal_id"])
            if not proposal or proposal.collaboration_session_id != task_id:
                raise ConflictError("未找到当前提案会话的草案")
            return {"status": "reviewing", "target_id": proposal.id, "diff": proposal.diff.model_dump(mode="json"),
                    "scope_day_indexes": scope, "base_version_id": base_id, "session_id": task_id}

    def recover_execution(self, trip_id, descriptor, *, isolated=False):
        from app.workflow.task_lease import current_lease

        lease = current_lease()
        config = self._config(trip_id, thread_id=descriptor["thread_id"])
        snapshot = self.graph.get_state(config)
        values = snapshot.values or {}
        interrupts = [item.value for task in snapshot.tasks for item in task.interrupts if isinstance(item.value, dict)]
        ready = bool(interrupts and (snapshot.next, interrupts[0].get("type")) in {
            (("plan_gate",), "plan_confirmation"),
            (("proposal_gate",), "proposal_confirmation"),
            (("requirements_gate",), "requirements_confirmation"),
        })
        expected_target = values.get("proposal_id") or values.get("draft_version_id")
        if ready and interrupts[0].get("type") in {"plan_confirmation","proposal_confirmation"}:
            ready = expected_target is not None and expected_target in {
                interrupts[0].get("proposal_id"), interrupts[0].get("version_id"),
            }
        marker = (values.get("execution_task_id"), values.get("effect_watermark", -1))
        effects = lease.effects()
        compatible = (
            values.get("trip_id") == trip_id and values.get("run_id") == descriptor["run_id"]
            and descriptor["prompt_version"] == self.settings.prompt_version
            and descriptor["offline"] == self.settings.offline_demo
        )
        if (not compatible or marker[0] != lease.task_id or (interrupts and not ready) or
            (marker[1] != effects and not (ready and marker[1] + 1 == effects)) or
            any(task.error for task in snapshot.tasks)):
            raise ConflictError("没有可安全续跑的检查点；可能已有外部调用发出，请手动重试",
                                code="unsafe_checkpoint")
        self.repo.mark_run_running(descriptor["run_id"])
        from app.workflow.telemetry import event
        event("worker", "checkpoint_recovered", name=snapshot.next[0] if snapshot.next else "complete",
              outcome="ready" if interrupts or not snapshot.next else "resumed")
        with interaction_scope(descriptor["interaction_id"]):
            return self._execute_graph(self.repo.require_trip(trip_id), descriptor["run_id"], None,
                                       descriptor["interaction_id"], config=config, isolated=isolated,
                                       recovered_snapshot=snapshot if interrupts or not snapshot.next else None,
                                       recovering=True)

    def start(self, trip: Trip, message: str, *, input_data=None, input_kind="user_request", source_interaction_id=None, saved_execution=None) -> WorkflowResult:
        """在执行前保存原始输入；模型抽取的需求与用户原话分别记录，不能互相冒充。"""
        run_id = new_id("run")
        mode = "offline_demo" if self.settings.offline_demo else "real"
        self.repo.create_run(run_id, trip.id, mode, self.settings.prompt_version)
        # 需求 PATCH 已记录真实字段，服务端生成的“请继续”只作为执行指令，不伪造成第二条用户原话。
        interaction_id = self.history.append(trip.id, run_id=run_id, parent_id=source_interaction_id,
            kind="workflow_continuation" if source_interaction_id else input_kind,
            role="system" if source_interaction_id else "user", status="submitted",
            content={"message": message, "submitted_fields": input_data or {}},
            references=[{"kind": "version", "id": trip.accepted_version_id}] if trip.accepted_version_id else [])
        trip.last_run_id = run_id
        self._save_trip(trip)
        state = self._base_state(trip, run_id, message)
        state["saved_execution"] = saved_execution
        return self._execute(trip, run_id, state, interaction_id=interaction_id)

    def resume(self, trip: Trip, decision: dict[str, Any], *, source_interaction_id=None) -> WorkflowResult:
        """记录用户提交的动作及当时确认对象；是否实际生效由后续状态观察单独表达。"""
        with self._lock:
            from app.context.summary import HistoryContext
            HistoryContext(RunContext(self.repo, trip.id, trip.last_run_id or "")).invalidate_stale()
            pending = self._pending(trip.id)
        if not pending:
            raise ConflictError("当前没有等待确认的动作，不能提交确认")
        run_id = trip.last_run_id
        if not run_id or not self.repo.get_run(run_id):
            run_id = new_id("run")
            mode = "offline_demo" if self.settings.offline_demo else "real"
            self.repo.create_run(run_id, trip.id, mode, self.settings.prompt_version)
            trip.last_run_id = run_id
        else:
            self.repo.mark_run_running(run_id)
        references = [{"kind": kind, "id": pending[key]} for key, kind in (
            ("version_id", "version"), ("base_version_id", "version"), ("proposal_id", "proposal")) if pending.get(key)]
        target = {key: pending[key] for key in ("type", "version_id", "proposal_id", "base_version_id",
                  "scope_day_indexes", "requirements") if key in pending}
        interaction_id = self.history.append(trip.id, run_id=run_id, parent_id=source_interaction_id,
            kind="user_decision", role="user", status="submitted",
            content={"decision": decision, "target": target}, references=references)
        trip.pending_action = None
        self._save_trip(trip)
        return self._execute(trip, run_id, Command(resume=decision), interaction_id=interaction_id)

    def _execute(self, trip: Trip, run_id: str, graph_input: Any, *, interaction_id=None) -> WorkflowResult:
        """同一输入贯穿本次暂停或结束；恢复仍使用现有 LangGraph 检查点。"""
        with interaction_scope(interaction_id):
            return self._execute_graph(trip, run_id, graph_input, interaction_id)

    def _record_history_result(self, trip, run_id, state, interaction_id, status):
        """保存服务端观察到的状态及资源引用；不把 submitted 动作或系统建议标成用户已批准。

        内容不复制资料正文、模型私有思考或工具大结果。历史读取不能驱动状态恢复；
        当前确认状态、版本和来源仍需从各自仓储读取，避免恢复旧的积极结论。
        """
        references = []
        for key, kind in (("draft_version_id", "version"), ("base_version_id", "version"), ("proposal_id", "proposal")):
            if state.get(key):
                references.append({"kind": kind, "id": state[key]})
        if trip.accepted_version_id:
            references.append({"kind": "version", "id": trip.accepted_version_id})
        # Evidence 的运行标签并非所有历史来源都有；引用实际工作流使用的证据 ID，
        # 不以不完整的 _run_id 标签猜测来源归属，读取时仍按当前旅行重新检查。
        references.extend({"kind": "evidence", "id": ev["id"]} for ev in state.get("evidence", [])
                          if isinstance(ev, dict) and ev.get("id"))
        memory_context = state.get("memory_context") or {}
        references.extend({"kind": "memory", "id": hit["memory_id"], "version": hit["version"]}
                          for key in ("constraints", "preferences") for hit in memory_context.get(key, [])
                          if hit.get("memory_id") and hit.get("version"))
        references = list({(ref["kind"], ref["id"], ref.get("version")): ref for ref in references}.values())
        self.history.append(trip.id, run_id=run_id, parent_id=interaction_id, kind="workflow_result", role="system",
            status="failed" if trip.stage == TripStage.FAILED else status, references=references, content={
                "stage": trip.stage.value, "requirements_confirmed": trip.requirements_confirmed,
                "requirements": trip.requirements.model_dump(mode="json"),
                "accepted_version_id": trip.accepted_version_id,
                "scope_day_indexes": state.get("scope") or [], "base_version_id": state.get("base_version_id"),
                "outcome": state.get("outcome"), "error_code": state.get("error_code"),
                "pending_type": (trip.pending_action or {}).get("type"),
                "memory_source_snapshot": memory_context.get("source_snapshot"),
            })
        if trip.pending_action:
            pending = trip.pending_action
            # 系统展示的待确认内容只保存语义与引用；完整草案由不可变版本回读。
            self.history.append(trip.id, run_id=run_id, parent_id=interaction_id, kind="system_suggestion",
                role="assistant", status="pending", references=references, content={
                    "type": pending.get("type"), "title": pending.get("title"), "message": pending.get("message"),
                    "questions": (pending.get("data") or pending).get("questions", []),
                    "requires_user_confirmation": pending.get("type") in {
                        "requirements_confirmation", "plan_confirmation", "proposal_confirmation"}})

    def _execute_graph(self, trip: Trip, run_id: str, graph_input: Any, interaction_id, *, config=None, isolated=False,
                       recovering=False, recovered_snapshot=None) -> WorkflowResult:
        """保持现有运行、异常及人工确认语义，额外记录输入对应的处理结果。"""
        runtime = RunContext(self.repo, trip.id, run_id, mode="offline" if self.settings.offline_demo else "real", settings=self.settings)
        try:
            from contextlib import nullcontext
            from app.workflow.task_lease import current_continuation, current_lease
            config = config or self._config(trip.id)
            if (lease := current_lease()) and not recovering:
                if isinstance(graph_input, dict):
                    graph_input = {**graph_input, "execution_task_id": lease.task_id, "effect_watermark": lease.effects()}
                lease.record_graph({"run_id": run_id, "thread_id": config["configurable"]["thread_id"],
                                    "interaction_id": interaction_id, "conditions": current_continuation(),
                                    "prompt_version": self.settings.prompt_version, "offline": self.settings.offline_demo})
            with nullcontext() if isolated else self._lock:
                if recovered_snapshot is None:
                    result = self.graph.invoke(graph_input, config)
                    snapshot = self.graph.get_state(config)
                else:
                    snapshot = recovered_snapshot
                    result = snapshot.values
            pending = None
            for task in snapshot.tasks:
                for item in task.interrupts:
                    value = item.value
                    pending = value if isinstance(value, dict) else {"type": "unknown", "value": value}
            fresh = self.repo.get_trip(trip.id) or trip
            if pending:
                fresh.pending_action = pending
                fresh.updated_at = now_local()
                self.repo.save_trip(fresh)
                status = "interrupted"
            else:
                # 澄清类结束没有 interrupt，pending_action 由节点设置，不能在这里清空
                fresh.updated_at = now_local()
                self.repo.save_trip(fresh)
                pending_type = (fresh.pending_action or {}).get('type')
                if pending_type in {'hotel_quote_required', 'clarification', 'needs_user_decision'}:
                    status = "waiting_for_input"
                elif fresh.stage == TripStage.FAILED:
                    # 工作流正常结束不等于业务规划成功；失败原因单独记录。
                    status = "completed_with_issues"
                else:
                    status = "completed"
            self.repo.finish_run(run_id, status)
        except Exception as exc:
            message = exc.message if isinstance(exc, AppError) else f"{type(exc).__name__}: {exc}"
            code = exc.code if isinstance(exc, AppError) else "workflow_error"
            failed_agent = (exc.details or {}).get('agent') if isinstance(exc, AppError) and isinstance(exc.details, dict) else None
            runtime.event("system", "error", message, status="failed", payload={"code": code, "agent": failed_agent})
            fresh = self.repo.get_trip(trip.id) or trip
            fresh.stage = TripStage.FAILED
            fresh.pending_action = _pending_action(
                "error", "当前条件需要调整" if code == 'planner_refused' else "运行失败", message,
                {"code": code, "suggestions": ['可以调整预算、日期、交通方式或住宿条件，保存后再更新方案。',
                  '已保存的条件和查询资料会保留；尚未核验的费用不会被视为免费。']} if code == 'planner_refused' else {"code": code}
            )
            fresh.last_error = message
            fresh.updated_at = now_local()
            self.repo.save_trip(fresh)
            self.repo.finish_run(run_id, "failed", error=message[:1000])
            if not isolated:
                self._record_history_result(fresh, run_id, {"error_code": code}, interaction_id, "failed")
            if isinstance(exc, AppError):
                if exc.details is None:
                    exc.details = {"trip_id": trip.id}
                raise
            raise AppError(message, code=code, status_code=500, details={"trip_id": trip.id}) from exc
        # 业务可能已提交正式版本。历史写入失败不能进入上面的业务异常分支，
        # 否则会把已接受的旅行改成 FAILED 并伪造第二个业务结论；调用方应先回读当前状态。
        try:
            if not isolated:
                self._record_history_result(fresh, run_id, dict(result or {}), interaction_id, status)
        except Exception as exc:
            raise AppError("业务已处理，但交互历史保存失败；请先刷新当前旅行状态，勿重复提交确认",
                           code="interaction_history_unavailable", status_code=503,
                           details={"trip_id": trip.id}) from exc
        return WorkflowResult(trip=fresh, state=dict(result or {}), pending=pending, run_id=run_id, status=status)
