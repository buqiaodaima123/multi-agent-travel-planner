"""API 服务层：把 HTTP 请求接到工作流、存储和资料库。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from copy import deepcopy
from threading import RLock

from app.agents.base import LLMClient
from app.agents.coordinator import CoordinatorAgent, apply_requirements_patch, normalize_requirements
from app.api.schemas import MemoryCreateRequest, MemoryUpdateRequest, MemorySearchRequest
from app.config import Settings
from app.context.history import interaction_scope
from app.domain.models import (
    DocumentRecord,
    Trip,
    TripRequirements,
    TripStage,
    ItineraryVersion,
    new_id,
)
from app.errors import ConflictError, ConfigurationError, InputError, NotFoundError
from app.memory import MemoryService
from app.memory.context import build_query, explicit_preferences
from app.retrieval.store import DocumentStore
from app.storage.db import Repository
from app.tools.base import RunContext
from app.workflow.graph import TripWorkflow, WorkflowResult

ACCEPT_WORDS = {"确认", "可以", "没问题", "好的", "好", "接受", "同意", "确认需求", "就这样", "确认并开始规划", "接受行程", "接受这份行程", "应用修改", "确认修改"}
CANCEL_WORDS = {"取消", "不要了", "算了", "不改了"}


def _validate_transport_modes(payload: dict[str, Any]) -> None:
    if "allowed_modes" not in payload:
        return
    modes = payload["allowed_modes"]
    if not isinstance(modes, list) or not modes or any(mode not in {"flight", "train"} for mode in modes):
        raise InputError("往返交通方式只支持 flight（航空）和 train（铁路），请重新选择")


def _coerce_requirements(data: dict[str, Any]) -> TripRequirements:
    payload = dict(data or {})
    _validate_transport_modes(payload)
    payload.pop("destination_details",None)
    start = payload.get("start_date")
    end = payload.get("end_date")
    if start and isinstance(payload.get("earliest_departure"), str):
        value = payload["earliest_departure"]
        if len(value) <= 5 and ":" in value:
            payload["earliest_departure"] = f"{start}T{value}"
    if end and isinstance(payload.get("latest_return"), str):
        value = payload["latest_return"]
        if len(value) <= 5 and ":" in value:
            payload["latest_return"] = f"{end}T{value}"
    for field, date_key in (("earliest_departure", "start_date"), ("latest_return", "end_date")):
        value = payload.get(field)
        if isinstance(value, str) and len(value) <= 5 and ":" in value and not payload.get(date_key):
            payload.pop(field, None)
    try:
        req = TripRequirements.model_validate(payload)
        # 校验后的类型安全，但仍只取用户提交的字段，避免默认值变成明确选择。
        req.preference_overrides = explicit_preferences(req.model_dump(mode="json", include=set(payload)))
    except Exception as exc:
        raise InputError(f"需求字段不合法：{exc}") from exc
    return normalize_requirements(req)


class TripService:
    def __init__(self, settings: Settings, repo: Repository, store: DocumentStore, workflow: TripWorkflow) -> None:
        self.settings = settings
        repo.java_publication_managed = settings.auth_mode == "internal"
        self.repo = repo
        self.store = store
        self.workflow = workflow
        # HTTP 与工作流共享一个记忆管理入口，状态修改后立即被下次运行读取。
        self.memory = workflow.memory
        self._condition_lock = RLock()
        self._jobs = {}
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="travel-plan")

    def search_memories(self, request: MemorySearchRequest) -> dict[str, Any]:
        """供调试与 UI 解释命中；读取与工作流相同的旅行上下文，不调用模型或写记忆。"""
        trip = self.repo.get_trip(request.trip_id)
        if not trip:
            raise NotFoundError(f"旅行不存在：{request.trip_id}")
        query = build_query(trip.requirements, trip_id=trip.id, task=request.task, text=request.query)
        query.keys = request.keys
        query.top_k = request.top_k
        query.preference_char_budget = request.preference_char_budget
        # max_constraints 是弃用的兼容参数，不再传给业务链路以防恢复旧裁剪行为。
        return self.memory.search(query).model_dump(mode="json")

    # ---------- create / message ----------
    def create_trip(
        self, *, message: str, requirements: dict[str, Any], title: str | None = None
    ) -> dict[str, Any]:
        if not self.settings.offline_demo and not self.settings.llm_configured:
            raise ConfigurationError(
                "未配置 LLM_API_KEY，无法调用协调/规划 Agent。请填写 .env，或显式设置 TRAVEL_OFFLINE_DEMO=1 使用带标记的离线演示数据。"
            )
        req = _coerce_requirements(requirements)
        trip = Trip(
            requirements=req,
            offline_mode=self.settings.offline_demo,
            title=title or self._title(req),
        )
        self.repo.create_trip(trip)
        result = self.workflow.start(trip, message.strip(), input_data=requirements)
        return self.view(result.trip.id)

    def _condition_state(self, trip: Trip) -> dict:
        state = self.repo.get_condition_state(trip.id)
        if "baseline" not in state:
            pending = trip.pending_action or {}
            state = {"baseline": trip.requirements.model_dump(mode="json"), "instructions": [], "undo": [],
                     "questions": pending.get("data", {}).get("questions", []) if pending.get("type") == "clarification" else [],
                     **state}
        return state

    def _condition_reply(self, trip_id: str, text: str, parent_id=None) -> None:
        self.workflow.history.append(trip_id, parent_id=parent_id, kind="condition_reply", role="assistant",
                                     status="saved", content={"message": text})

    def send_message(self, trip_id: str, message: str, *, background=False) -> dict[str, Any]:
        from app.domain.condition_updates import EXECUTE, quick_patch
        trip = self.repo.require_trip(trip_id)
        if self.is_planning(trip_id):
            trip.requirements = TripRequirements.model_validate(self._condition_state(trip).get("latest_requirements", trip.requirements.model_dump(mode="json")))
        message = message.strip()
        if not message:
            raise InputError("消息不能为空")
        source_id = self.workflow.history.append(trip_id, run_id=trip.last_run_id, kind="user_request",
            role="user", status="submitted", content={"message": message})
        pending = None if self.is_planning(trip_id) or self._condition_state(trip).get("dispatch_interrupted") else self.workflow.get_pending(trip_id)
        if message in {"接受行程", "接受这份行程", "接受这份方案"} and pending:
            return self.respond(trip_id, "accept", {}, source_interaction_id=source_id)
        if message in {"撤销本次修改", "撤销最近一次修改"}:
            return self.undo_conditions(trip_id)
        if message == "放弃全部修改":
            return self.undo_conditions(trip_id, all_changes=True)
        if message in CANCEL_WORDS and pending:
            return self.respond(trip_id, "cancel", {}, source_interaction_id=source_id)
        # 假设和咨询绝不自动覆盖需求，也不因出现“重新规划”字样而执行。
        import re
        inquiry = bool(re.search(r"如果|假如|为什么|为何|怎么.*(?:规划|更新)|(?:规划|更新).*什么意思", message))
        execute = (bool(EXECUTE.search(message)) or message in {"确认需求", "确认并开始规划"}
                   or (message == "确认" and pending and pending.get("type") == "requirements_confirmation")) and not inquiry
        if re.search(r"(?:不要|不用|别|不必|暂不|先不|无需).{0,8}(?:规划|生成|更新|应用)", message):
            execute = False
        if inquiry:
            from app.domain.condition_updates import answer_existing
            self._condition_reply(trip_id, answer_existing(self.view(trip_id), message), source_id)
            return self.view(trip_id)
        patch = quick_patch(message, trip.requirements)
        scope, instruction, questions = [], "", []
        if patch is None:
            from app.domain.condition_updates import quick_revision
            scope = quick_revision(message, trip.requirements.days)
            if scope:
                patch, instruction = {}, message
        if patch is None:
            with interaction_scope(source_id):
                decision = self._coordinator_merge(trip, message)
            values = decision.requirements.model_dump(mode="json")
            patch = {key: values[key] for key in decision.patch_fields if key in values}
            scope = decision.revision.scope_day_indexes if decision.revision else []
            instruction = message if scope else ""
            questions = [q.strip() for q in decision.questions if q.strip()]
            if not patch and not instruction and re.fullmatch(r"\d+(?:\.\d+)?", message):
                questions = ["这个数字指总预算、人均预算、人数还是旅行天数？"]
        state = self._condition_state(trip)
        state["questions"] = list(dict.fromkeys(questions))
        self.repo.save_condition_state(trip_id, state)
        if patch or instruction:
            self._save_conditions(trip, patch, source_id, instruction=instruction, scope=scope)
        if execute:
            return self.begin_plan(trip_id, source_id=source_id) if background else self.execute_conditions(trip_id, source_id=source_id)
        trip = self.repo.require_trip(trip_id)
        missing = list(dict.fromkeys([item.question for item in trip.requirements.required_missing()] + questions))
        from app.domain.destination import is_region
        if is_region(trip.requirements.destination_city or trip.requirements.destination_region) and not trip.requirements.destination_landmarks:
            missing.extend(questions or ["想游览这个省份的哪些城市或景点？可以告诉我偏好，我来推荐路线。"])
        from app.domain.condition_updates import LABELS
        labels = list(dict.fromkeys(LABELS.get(key, key) for key in patch if key != "preference_overrides"))
        reply = "已保存：" + "、".join(labels + (["局部行程调整"] if instruction else [])) + "。准备好后点击开始规划／更新方案。" if patch or instruction else "条件未变化。可以继续补充，或点击开始规划。"
        if missing:
            reply += "\n还需要补充：" + "；".join(dict.fromkeys(missing))
        self._condition_reply(trip_id, reply, source_id)
        return self.view(trip_id)

    def _save_conditions(self, trip: Trip, patch: dict, source_id=None, *, instruction="", scope=None) -> None:
        from app.domain.condition_updates import changes
        state = self._condition_state(trip)
        if self.is_planning(trip.id):
            trip.requirements = TripRequirements.model_validate(state.get("latest_requirements", state.get("executing_requirements", trip.requirements.model_dump(mode='json'))))
        before = trip.requirements.model_dump(mode="json")
        updated = apply_requirements_patch(trip.requirements, patch)
        after = updated.model_dump(mode="json")
        # 改旅行天数不能悄悄突破明确的返家截止时间。
        date_fields = {"start_date", "end_date", "duration_days", "latest_return", "earliest_departure"}
        if set(patch) & date_fields and updated.start_date and updated.end_date and updated.duration_days and updated.days != updated.duration_days:
            raise InputError("旅行天数与起止日期冲突，请同时明确新的返程日期和最晚返回（到站／落地）时间。")
        if after != before or instruction:
            state.setdefault("undo", []).append({"requirements": before, "instructions": state.get("instructions", [])[:]})
            state["undo"] = state["undo"][-30:]
            if instruction:
                instructions = [item for item in state.get("instructions", []) if item["scope"] != (scope or [])]
                instructions.append({"scope": scope or [], "instruction": instruction})
                state["instructions"] = instructions
        trip.requirements = updated
        trip.title = self._title(updated)
        if self.is_planning(trip.id):
            state["latest_requirements"] = after
        else:
            self.repo.save_trip(trip)
        self.repo.save_condition_state(trip.id, state)
        self.workflow.history.append(trip.id, parent_id=source_id, kind="requirements_update", role="system",
            status="saved", content={"changed_fields": [c["field"] for c in changes(after, before)],
                                     "requirements": after, "planning_started": False,
                                     "requirements_confirmed": trip.requirements_confirmed})

    def undo_conditions(self, trip_id: str, all_changes=False) -> dict[str, Any]:
        trip = self.repo.require_trip(trip_id)
        state = self._condition_state(trip)
        if all_changes:
            trip.requirements = TripRequirements.model_validate(state.get("executing_requirements", state["baseline"]) if self.is_planning(trip_id) else state["baseline"])
            state.update(instructions=[], undo=[], questions=[])
        elif state.get("undo"):
            previous = state["undo"].pop()
            trip.requirements = TripRequirements.model_validate(previous["requirements"])
            state["instructions"] = previous["instructions"]
        trip.title = self._title(trip.requirements)
        if self.is_planning(trip_id):
            state["latest_requirements"] = trip.requirements.model_dump(mode="json")
        else:
            self.repo.save_trip(trip)
        self.repo.save_condition_state(trip_id, state)
        self._condition_reply(trip_id, "已放弃全部尚未应用的修改。" if all_changes else "已撤销最近一次条件修改。")
        return self.view(trip_id)

    def is_planning(self, trip_id):
        return bool(self._jobs.get(trip_id, {}).get("running"))

    def collaboration_revision_status(self, trip_id, request_id):
        trip = self.repo.require_trip(trip_id)
        record = deepcopy(self._condition_state(trip).get("shared_revisions", {}).get(request_id))
        if not record:
            raise NotFoundError("修改任务不存在")
        if record.get("target_id"):
            proposal = self.repo.get_proposal(record["target_id"])
            if proposal:
                record["diff"] = proposal.diff.model_dump(mode="json")
                if proposal.status.value == "accepted":
                    record["status"] = "saved"
                    versions = self.repo.list_versions(trip_id)
                    saved = next((v for v in versions if v.base_version_id == record["base_version_id"]
                                  and v.revision_scope == record["scope_day_indexes"]
                                  and v.status.value in {"accepted", "superseded"}), None)
                    record["saved_version_id"] = saved.id if saved else None
                elif proposal.status.value in {"cancelled", "conflict"}:
                    record["status"] = "cancelled" if proposal.status.value == "cancelled" else "failed"
                    record["error"] = "修改已取消，保留原方案" if record["status"] == "cancelled" else "正式版本已变化，请重新提交"
        if record["status"] == "planning" and not self.is_planning(trip_id):
            record.update(status="failed", error="执行已中断，原方案保留；创建者可重试")
        return record

    def begin_collaboration_revision(self, trip_id, body, *, background=True):
        with self._condition_lock:
            trip = self.repo.require_trip(trip_id)
            state = self._condition_state(trip)
            records = state.setdefault("shared_revisions", {})
            previous = records.get(body.request_id)
            scope = sorted(set(body.scope_day_indexes))
            instruction = body.instruction.strip()
            if not instruction or any(type(i) is not int or i < 0 or i >= trip.requirements.days for i in scope):
                raise InputError("请明确有效的修改日期和修改要求")
            request = {"request_id": body.request_id, "base_version_id": body.base_version_id,
                       "scope_day_indexes": scope, "instruction": instruction}
            if previous:
                if any(previous.get(key) != value for key, value in request.items()):
                    raise ConflictError("相同提案编号不能提交不同内容")
                status = self.collaboration_revision_status(trip_id, body.request_id)
                if status["status"] != "failed":
                    return status
            if self.is_planning(trip_id):
                raise ConflictError("当前旅行正在规划，请完成后再审核修改")
            view = self.view(trip_id)
            base = view.get("accepted_version")
            if not base or base["id"] != body.base_version_id:
                raise ConflictError("提案基于的正式版本已经变化，请重新提交")
            pending = view.get("pending_action")
            if (pending and (not previous or pending.get("type") in {"plan_confirmation", "proposal_confirmation", "requirements_confirmation", "clarification"})) or view["condition_updates"]["changes"]:
                raise ConflictError("请先处理已有草案或尚未应用的旅行条件")
            instructions = state.get("instructions", [])
            if instructions and (not previous or any(item != {"scope": scope, "instruction": instruction} for item in instructions)):
                raise ConflictError("已有其他待处理修改，请先完成或放弃")
            source = self.workflow.history.append(trip_id, kind="shared_revision", role="user", status="submitted",
                content=request, references=[{"kind": "version", "id": base["id"]}])
            self._save_conditions(trip, {}, source, scope=scope, instruction=instruction)
            state = self._condition_state(self.repo.require_trip(trip_id))
            state.setdefault("shared_revisions", {})[body.request_id] = {**request, "status": "planning", "error": None}
            state["active_shared_revision"] = body.request_id
            state["questions"] = []
            self.repo.save_condition_state(trip_id, state)
            if background:
                self.begin_plan(trip_id, source_id=source)
        if not background:
            self.execute_conditions(trip_id, source_id=source)
        return self.collaboration_revision_status(trip_id, body.request_id)

    def begin_plan(self, trip_id, *, source_id=None):
        with self._condition_lock:
            if self.is_planning(trip_id):
                return self.view(trip_id)
            initial = self.view(trip_id)
            trip = self.repo.require_trip(trip_id)
            state = self._condition_state(trip)
            if state.get('questions'):
                self._condition_reply(trip_id, '开始规划前还需要明确：' + '；'.join(state['questions']), source_id)
                return initial
            snapshot = trip.requirements.model_dump(mode='json')
            consumed = state.get('instructions', [])
            state.update(executing_requirements=snapshot, latest_requirements=snapshot, instructions=[], undo=[])
            self.repo.save_condition_state(trip_id, state)
            self._jobs[trip_id] = {"running": True, "view": initial, 'snapshot': snapshot, 'consumed': consumed}
            context = copy_context()
            self._jobs[trip_id]['future'] = self._executor.submit(context.run, self.execute_conditions, trip_id, source_id=source_id, reserved=True)
            return self.view(trip_id)

    def execute_conditions(self, trip_id: str, *, source_id=None, reserved=False) -> dict[str, Any]:
        from app.domain.condition_updates import changes
        with self._condition_lock:
            if not reserved:
                if self.is_planning(trip_id):
                    return self.view(trip_id)
                self._jobs[trip_id] = {"running": True, "view": self.view(trip_id)}
            trip = self.repo.require_trip(trip_id)
            state = self._condition_state(trip)
            interrupted = bool(state.get("dispatch_interrupted"))
            if reserved:
                trip.requirements = TripRequirements.model_validate(self._jobs[trip_id]['snapshot'])
            if state.get("questions") and not reserved:
                self._jobs[trip_id]["running"] = False
                self._condition_reply(trip_id, "开始规划前还需要明确：" + "；".join(state["questions"]), source_id)
                return self.view(trip_id)
            changed = changes(trip.requirements.model_dump(mode="json"), state["baseline"])
            consumed = self._jobs[trip_id]['consumed'] if reserved else state.get("instructions", [])
            scope = sorted({day for item in consumed for day in item["scope"]}) if not changed else []
            instruction = "\n".join(item["instruction"] for item in consumed)
            current = self._jobs[trip_id]["view"]
            if current.get("draft"):
                state["display_draft_id"] = current["draft"]["id"]
            snapshot = trip.requirements.model_dump(mode="json")
            if not reserved:
                state.update(executing_requirements=snapshot, latest_requirements=snapshot, instructions=[], undo=[])
            self.repo.save_condition_state(trip_id, state)
            decision_id = self.workflow.history.append(trip_id, parent_id=source_id, kind="user_decision", role="user",
                status="submitted", content={"decision": {"action": "confirm"}, "target": {
                    "type": (trip.pending_action or {}).get("type", "saved_conditions"), "requirements": snapshot}})
            trip.requirements_confirmed = True
            self.repo.save_trip(trip)
        from app.workflow.task_lease import continue_conditions
        continuation = {"current": {key: current.get(key) for key in ("draft", "proposal", "accepted_version")},
                        "snapshot": snapshot, "consumed": consumed, "scope": scope, "changed": changed}
        error = None
        try:
            with continue_conditions(continuation):
                pending = None if interrupted else self.workflow.get_pending(trip_id)
                if scope and pending and pending.get("type") == "plan_confirmation":
                    self.workflow.resume(trip, {"action": "edit", "requirements_patch": {}, "scope_day_indexes": scope,
                        "instruction": instruction}, source_interaction_id=decision_id)
                else:
                    from app.domain.condition_updates import recalc_scope
                    reusable = current.get('draft') or current.get('accepted_version')
                    reuse_version_id = reusable['id'] if reusable and not instruction and changed and all(
                        item['field'] in {'budget', 'budget_mode', 'budget_scope'} for item in changed) else None
                    # 影响范围由字段依赖决定；交通条件未变时复用当前方案班次，不再发起报价查询。
                    recalc = recalc_scope([item['field'] for item in changed])
                    reuse_transport = self._reusable_transport(current) if not interrupted and not recalc["transport"] else None
                    self.workflow.start(trip, instruction or "按已保存条件开始规划。", source_interaction_id=decision_id,
                                        saved_execution={"scope": scope, "instruction": instruction,
                                                         'reuse_version_id': reuse_version_id,
                                                         'recalc': recalc, 'transport': reuse_transport})
        except Exception as exc:
            error = exc
        self.finish_conditions(trip_id, continuation, error)
        if error is not None:
            if reserved:
                self._jobs[trip_id]["error"] = str(error)
            else:
                raise error
        return self.view(trip_id)

    def recover_conditions(self, trip_id, descriptor):
        self.workflow.recover_execution(trip_id, descriptor)
        if descriptor["conditions"] and "executing_requirements" in self._condition_state(self.repo.require_trip(trip_id)):
            self.finish_conditions(trip_id, descriptor["conditions"], None)
        return self.view(trip_id)

    def finish_conditions(self, trip_id, continuation, error):
        snapshot, current, consumed, changed, scope = (continuation[key] for key in
                                                       ("snapshot", "current", "consumed", "changed", "scope"))
        with self._condition_lock:
            fresh = self.repo.require_trip(trip_id)
            pending = fresh.pending_action or {}
            state = self._condition_state(fresh)
            latest = state.pop("latest_requirements", snapshot)
            queued_patch = {key: value for key, value in latest.items() if value != snapshot.get(key)}
            state.pop("executing_requirements", None)
            if error is None:
                state.pop("dispatch_interrupted", None)
            success = pending.get("type") in {"plan_confirmation", "proposal_confirmation"} and error is None
            shared = state.get("shared_revisions", {}).get(state.pop("active_shared_revision", ""))
            if shared:
                if success and pending.get("type") == "proposal_confirmation":
                    shared.update(status="reviewing", target_id=pending.get("data", {}).get("proposal_id") or pending.get("proposal_id"), error=None)
                else:
                    shared.update(status="failed", error=str(error) if error else pending.get("message") or fresh.last_error or "方案未通过核验，原行程保留")
            if success:
                state["baseline"] = fresh.requirements.model_dump(mode="json")
                target_id = (pending.get('data', {}).get('version_id') or pending.get('version_id')
                             or pending.get('data', {}).get('proposal_id') or pending.get('proposal_id'))
                target = self.repo.get_version(target_id) if pending.get('type') == 'plan_confirmation' else self.repo.get_proposal(target_id)
                previous = current.get('proposal') or current.get('draft') or current.get('accepted_version')
                old_cost = previous['budget']['total'] if previous else None
                new_cost = target.budget.total if target else None
                fields = [item['label'] for item in changed]
                summary = '已更新：' + ('、'.join(fields) if fields else '第' + '、'.join(str(i+1) for i in scope) + '天安排' if scope else '旅行方案')
                if old_cost is not None and new_cost is not None:
                    summary += f'；已计入费用 ¥{old_cost:g} → ¥{new_cost:g}'
                state['last_update'] = {'summary': summary, 'fields': fields, 'scope': scope,
                    'cost_before': old_cost, 'cost_after': new_cost}
                for item in state.get('undo', []):
                    delta = {key: value for key, value in item['requirements'].items() if value != snapshot.get(key)}
                    item['requirements'] = apply_requirements_patch(fresh.requirements, delta).model_dump(mode='json')
                if pending.get("type") == "plan_confirmation":
                    state["display_draft_id"] = target_id
                self._condition_reply(trip_id, summary + '。' + ("运行期间新增的条件已保存，点击更新方案后再应用。" if queued_patch or state.get("instructions") else ""))
            else:
                queued_scopes = [item["scope"] for item in state.get("instructions", [])]
                state["instructions"] = [item for item in consumed if item["scope"] not in queued_scopes] + state.get("instructions", [])
            if not queued_patch:
                state["questions"] = pending.get("data", {}).get("questions", []) if pending.get("type") == "clarification" else []
            fresh.requirements = apply_requirements_patch(fresh.requirements, queued_patch) if queued_patch else fresh.requirements
            fresh.title = self._title(fresh.requirements)
            self.repo.save_trip(fresh)
            self.repo.save_condition_state(trip_id, state)
            if trip_id in self._jobs:
                self._jobs[trip_id]["running"] = False

    def _reusable_transport(self, view: dict) -> dict | None:
        """从当前视图取出方案采用的往返班次，供不涉及交通的条件更新复用。"""
        transport = (view or {}).get("transport") or {}
        picked = {}
        for key in ("outbound", "return"):
            plan = transport.get(key) or {}
            selected = next((item for item in plan.get("options", [])
                             if item.get("id") == plan.get("recommended_id")), None)
            if selected is None:
                return None
            picked["outbound" if key == "outbound" else "inbound"] = selected
        return picked

    def _condition_versions(self, trip: Trip, state: dict, draft, accepted) -> dict:
        """当前条件、正在计算的条件与方案采用的条件必须可区分，不能只看一个数字。"""
        from app.domain.condition_updates import changes
        condition_state = self._condition_state(trip)
        computing = condition_state.get("executing_requirements") if self.is_planning(trip.id) else None
        applied_source = draft or accepted
        return {
            "current": trip.requirements.model_dump(mode="json"),
            "computing": computing,
            "applied": (applied_source.requirements_snapshot or None) if applied_source else None,
            "applied_version_id": applied_source.id if applied_source else None,
            "applied_kind": ("draft" if draft else "accepted" if accepted else None),
            "pending_changes": changes(trip.requirements.model_dump(mode="json"), condition_state["baseline"]),
        }

    def _running_view(self, trip_id):
        from app.domain.condition_updates import changes
        data = deepcopy(self._jobs[trip_id]["view"])
        trip = self.repo.require_trip(trip_id)
        state = self._condition_state(trip)
        snapshot = state.get("executing_requirements", data["requirements"])
        latest = state.get("latest_requirements", snapshot)
        diff = changes(latest, snapshot)
        data.update(requirements=latest, execution={"running": True}, trip=trip.model_dump(mode="json"))
        data["condition_updates"] = {"changes": diff, "instructions": state.get("instructions", []),
            "count": len(diff) + len(state.get("instructions", [])), "can_undo": bool(state.get("undo")),
            "plan_requirements": state["baseline"], "questions": state.get("questions", [])}
        from app.domain.condition_updates import recalc_scope
        previous_versions = data.get("condition_versions") or {}
        data["condition_versions"] = {"current": latest, "computing": snapshot, "applied": previous_versions.get("applied"),
                                      "applied_version_id": previous_versions.get("applied_version_id"), "applied_kind": previous_versions.get("applied_kind"),
                                      "pending_changes": diff}
        data["recalc_scope"] = recalc_scope([item["field"] for item in diff])
        data["trip"]["requirements"] = latest
        data["run"] = self.repo.get_run(trip.last_run_id) if trip.last_run_id else None
        return data

    def _coordinator_merge(self, trip: Trip, message: str) -> Any:
        # 条件提取独立计费，不消耗已完成／失败的规划运行预算。
        run_id = new_id("run")
        if not self.repo.get_run(run_id):
            self.repo.create_run(
                run_id, trip.id, "offline_demo" if self.settings.offline_demo else "real", self.settings.prompt_version
            )
        runtime = RunContext(self.repo, trip.id, run_id, mode="offline" if self.settings.offline_demo else "real", settings=self.settings)
        runtime.condition_collection = True
        try:
            accepted = self.repo.get_accepted_version(trip.id)
            # 与图节点共用只读工具边界，临时消息条件仍由既有 build_query 规则解释。
            from app.tools.memory import create_memory_search_tool
            from app.context.contracts import ContextError
            search = create_memory_search_tool(self.memory, trip.id, lambda: trip.requirements, use_message_context=True)
            memory_call = runtime.invoke_tool("coordinator", search, {"task": "coordinator", "query": message})
            if not memory_call.ok:
                raise ContextError(memory_call.error_message, code=memory_call.error_code or "memory_constraints_unavailable")
            decision = CoordinatorAgent(self.settings, LLMClient(self.settings, runtime)).decide(
                req=trip.requirements,
                message=message,
                stage=trip.stage,
                accepted_summary=f"版本 {accepted.version_number}" if accepted else "暂无",
                runtime=runtime,
                memory_context=memory_call.data,
                collection_only=True,
            )
        except Exception:
            self.repo.finish_run(run_id, "failed", error="条件提取未完成")
            raise
        self.repo.finish_run(run_id, "completed")
        return decision

    def update_requirements(self, trip_id: str, patch: dict[str, Any], continue_run: bool = False) -> dict[str, Any]:
        _validate_transport_modes(patch)
        trip = self.repo.require_trip(trip_id)
        source_id = self.workflow.history.append(trip_id, kind="user_requirements_patch", role="user",
            status="submitted", content={"requirements_patch": patch, "continue_run": continue_run})
        self._save_conditions(trip, patch, source_id)
        condition_state = self._condition_state(self.repo.require_trip(trip_id))
        condition_state["questions"] = []
        self.repo.save_condition_state(trip_id, condition_state)
        if continue_run:
            return self.execute_conditions(trip_id, source_id=source_id)
        self._condition_reply(trip_id, "条件已保存，尚未应用到行程。", source_id)
        return self.view(trip_id)

    # ---------- respond ----------
    def respond(self, trip_id: str, action: str, patch: dict[str, Any], *, source_interaction_id=None) -> dict[str, Any]:
        """HTTP 明确动作与消息解析动作共用确认入口，保留原始消息的父引用。"""
        if self.is_planning(trip_id):
            raise ConflictError('正在规划，可以继续保存条件；请等待本次完成后导出或处理方案。')
        trip = self.repo.get_trip(trip_id)
        if not trip:
            raise NotFoundError(f"旅行不存在：{trip_id}")
        pending = None if self._condition_state(trip).get("dispatch_interrupted") else self.workflow.get_pending(trip_id)
        if not pending:
            raise ConflictError("当前没有等待确认的动作")
        kind = pending.get("type")
        if self.settings.auth_mode == "internal" and kind in {"plan_confirmation", "proposal_confirmation"} and action in {"accept", "confirm"}:
            raise ConflictError("正式版本由 Java 提交，请使用确认保存入口", code="java_publication_required")
        if kind == "requirements_confirmation" and action == "confirm":
            return self.execute_conditions(trip_id, source_id=source_interaction_id)
        if action == "edit":
            return self.update_requirements(trip_id, patch, continue_run=False)
        if action == "cancel":
            state = self._condition_state(trip)
            state.pop("display_draft_id", None)
            state.pop("last_update", None)
            self.repo.save_condition_state(trip_id, state)
        decision: dict[str, Any]
        if kind == "requirements_confirmation":
            if action == "edit":
                decision = {"action": "edit", "requirements_patch": patch}
            elif action == "confirm":
                decision = {"action": "confirm"}
            elif action == "cancel":
                decision = {"action": "cancel"}
            else:
                raise InputError("需求确认阶段只支持 confirm / cancel / edit")
        elif kind in {"plan_confirmation", "proposal_confirmation"}:
            if action in {"accept", "confirm"}:
                decision = {"action": "accept"}
            elif action in {"cancel", "reject"}:
                decision = {"action": "cancel"}
            else:
                raise InputError("行程/提案确认阶段只支持 accept / cancel")
        else:
            raise ConflictError(f"当前等待动作 {kind} 不支持通过该接口处理")
        self.workflow.resume(trip, decision, source_interaction_id=source_interaction_id)
        return self.view(trip_id)

    def cancel_pending(self, trip_id: str) -> dict[str, Any]:
        return self.respond(trip_id, "cancel", {})

    def save_trip(self, trip_id: str, target_id: str) -> dict[str, Any]:
        """确认当前看见的草案或提案，沿用工作流提交前复核。"""
        if self.settings.auth_mode == "internal":
            raise ConflictError("正式版本由 Java 提交，请使用业务服务入口", code="java_publication_required")
        if self.is_planning(trip_id):
            raise ConflictError("正在规划，请等待完成后再保存方案")
        view = self.view(trip_id)
        if view["condition_updates"]["count"]:
            raise ConflictError("最新条件尚未应用，请先更新方案再保存")
        candidate = view["proposal"] or view["draft"] or view["accepted_version"]
        if not candidate or candidate["id"] != target_id:
            raise ConflictError("当前方案已变化，请查看最新方案后再保存")
        pending = view["pending_action"]
        if not pending and view["accepted_version"] and candidate["id"] == view["accepted_version"]["id"]:
            return view
        if not pending or pending.get("type") not in {"plan_confirmation", "proposal_confirmation"}:
            raise ConflictError("请先处理当前旅行条件或核验问题")
        return self.respond(trip_id, "accept", {})

    def export_trip(self, trip_id: str, format: str, target_id: str) -> tuple[bytes, str]:
        """导出即保存这份方案；保留原核验/刷新/版本提交路径，用户无需额外接受一次。"""
        from app.domain.trip_export import render_trip
        if self.is_planning(trip_id):
            raise ConflictError('正在规划，请等待本次完成后再导出。')
        if format not in {"pdf", "png"}:
            raise InputError("请选择 PDF 或 PNG 图片格式")
        trip = self.repo.require_trip(trip_id)
        view = self.view(trip_id)
        if view["condition_updates"]["count"]:
            raise ConflictError("当前方案尚未应用最新条件。请先更新方案，或放弃尚未应用的修改后导出。")
        if view["pending_action"] and view["pending_action"].get("type") not in {"plan_confirmation", "proposal_confirmation"}:
            raise ConflictError("请先完成当前旅行条件或问题的处理，再导出行程")
        proposal = self.repo.get_proposal(view["proposal"]["id"]) if view["proposal"] else None
        if self.settings.auth_mode == "internal" and (proposal or view["draft"]):
            raise ConflictError("请先通过 Java 确认保存，再导出正式版本", code="java_publication_required")
        if proposal:
            base = self.repo.get_accepted_version(trip_id)
            if not base or base.id != proposal.base_version_id:
                raise ConflictError("行程版本已变化，请重新查看修改后再导出")
            candidate = ItineraryVersion(id=proposal.id, trip_id=trip_id,
                version_number=self.repo.next_version_number(trip_id), days=proposal.to_full_itinerary(base),
                budget=proposal.budget, issues=proposal.issues, summary=proposal.summary,
                base_version_id=base.id, revision_scope=proposal.scope_day_indexes)
        else:
            raw = view["draft"] or view["accepted_version"]
            if raw is None:
                raise ConflictError("请先生成行程，再选择导出格式")
            candidate = ItineraryVersion.model_validate(raw)
        if candidate.id != target_id:
            raise ConflictError("当前显示的方案已更新，请查看新方案后重新导出")
        # 先验证字体和文件生成，避免排版失败后却把未导出的草案误标成已保存。
        data = render_trip(trip.requirements, candidate, offline=trip.offline_mode, format=format)
        source = self.workflow.history.append(trip_id, kind="user_export_request", role="user", status="submitted",
            content={"format": format, "target_id": target_id},
            references=[{"kind": "proposal" if proposal else "version", "id": target_id}])
        if view["draft"] or proposal:
            saved = self.respond(trip_id, "accept", {}, source_interaction_id=source)
            raw = saved["accepted_version"]
            if raw is None or saved["pending_action"]:
                raise ConflictError("行程信息发生变化，请查看更新后的方案，再重新导出")
            accepted = ItineraryVersion.model_validate(raw)
            if (accepted.days != candidate.days or accepted.budget != candidate.budget
                    or accepted.version_number != candidate.version_number):
                raise ConflictError("行程费用或内容已更新，请重新查看后导出")
        else:
            accepted = candidate
        filename = f"行间-{trip.requirements.destination_city}-{trip.requirements.start_date}.{format}"
        self.workflow.history.append(trip_id, parent_id=source, kind="export_result", role="assistant", status="completed",
            content={"format": format, "version_number": accepted.version_number},
            references=[{"kind": "version", "id": accepted.id}])
        return data, filename

    # ---------- view ----------
    def view(self, trip_id: str) -> dict[str, Any]:
        if self.is_planning(trip_id):
            return self._running_view(trip_id)
        trip = self.repo.get_trip(trip_id)
        if not trip:
            raise NotFoundError(f"旅行不存在：{trip_id}")
        accepted = self.repo.get_accepted_version(trip_id)
        versions = self.repo.list_versions(trip_id)
        proposals = self.repo.list_proposals(trip_id)
        evidence = self.repo.list_evidence(trip_id)
        pending = trip.pending_action
        condition_state = self._condition_state(trip)
        from app.domain.condition_updates import changes
        condition_changes = changes(trip.requirements.model_dump(mode="json"), condition_state["baseline"])
        current_questions = list(dict.fromkeys([m.question for m in trip.requirements.required_missing()] + condition_state.get("questions", [])))
        if pending and pending.get("type") == "clarification" and "questions" in condition_state:
            pending = {**pending, "data": {**pending.get("data", {}), "questions": current_questions}} if current_questions else None
        if current_questions and not pending:
            pending = {"type": "clarification", "title": "还需要补充信息", "data": {"questions": current_questions}}
        state = self.workflow.get_state(trip_id)
        draft = None
        proposal = None
        if pending and pending.get("type") == "plan_confirmation":
            version_id = pending.get("data", {}).get("version_id") or pending.get("version_id")
            draft = self.repo.get_version(version_id) if version_id else None
        if pending and pending.get("type") == "proposal_confirmation":
            proposal_id = pending.get("data", {}).get("proposal_id") or pending.get("proposal_id")
            proposal = self.repo.get_proposal(proposal_id) if proposal_id else None
        if draft is None and accepted is None and condition_state.get("display_draft_id"):
            draft = self.repo.get_version(condition_state["display_draft_id"])
        raw_transport = state.get("transport_plans") or {}
        # 计算池只用于后端组合与预算比较；页面只需要展示候选与分层计数。
        transport = {
            key: {**plan, "candidates": [], "candidate_pool_size": len(plan.get("candidates") or [])}
            for key, plan in raw_transport.items() if isinstance(plan, dict)
        }
        run = self.repo.get_run(trip.last_run_id) if trip.last_run_id else None
        # 旅行工作区复用管理接口的生命周期分组，不把过期项误标为生效。
        memory_view = self.list_memories()
        documents = [
            {
                "id": doc.id,
                "title": doc.title,
                "kind": doc.kind,
                "source": doc.source,
                "published_at": doc.published_at.isoformat() if doc.published_at else None,
                "chunk_count": doc.chunk_count,
                "version": doc.version,
                "index_status": doc.index_status,
                "source_url": doc.source_url,
                "created_at": doc.created_at.isoformat(),
            }
            for doc in self.repo.list_documents(trip_id)
        ]
        from app.domain.recommendations import recommendation_view
        from app.domain.condition_updates import recalc_scope
        recalc = recalc_scope([item["field"] for item in condition_changes])
        partial = None
        if draft is None and accepted is None:
            from app.domain.models import EvidenceStatus
            research_evidence = [ev for ev in evidence if ev.status == EvidenceStatus.OK
                                 and ev.kind in {"poi", "restaurant", "hotel", "weather", "route", "document"}]
            if research_evidence or state.get("pois"):
                partial = {
                    "available": True,
                    "kinds": sorted({ev.kind for ev in research_evidence}),
                    "pois": len(state.get("pois") or []),
                    "restaurants": len(state.get("restaurants") or []),
                    "hotels": len(state.get("hotels") or []),
                    "weather_days": len(state.get("weather") or []),
                    "note": "这些是已查询的资料，不是通过核验的完整方案；缺少交通或住宿报价时不会生成正式行程",
                }
        return {
            "execution": {"running": False, "error": self._jobs.get(trip_id, {}).get("error")},
            "condition_updates": {"changes": condition_changes, "instructions": condition_state.get("instructions", []),
                "count": len(condition_changes) + len(condition_state.get("instructions", [])),
                "questions": current_questions,
                "can_undo": bool(condition_state.get("undo")), "plan_requirements": condition_state["baseline"],
                "last_update": condition_state.get('last_update')},
            "condition_versions": self._condition_versions(trip, state, draft, accepted),
            "recalc_scope": recalc,
            "partial": partial,
            "recommendations": recommendation_view(trip.requirements, state, evidence, offline_demo=self.settings.offline_demo),
            "trip": trip.model_dump(mode="json"),
            "requirements": trip.requirements.model_dump(mode="json"),
            "accepted_version": accepted.model_dump(mode="json") if accepted else None,
            "draft": draft.model_dump(mode="json") if draft else None,
            "proposal": proposal.model_dump(mode="json") if proposal else None,
            "pending_action": pending,
            "versions": [
                {
                    "id": version.id,
                    "version_number": version.version_number,
                    "status": version.status.value,
                    "total": version.budget.total,
                    "created_at": version.created_at.isoformat(),
                    "summary": version.summary,
                }
                for version in versions
            ],
            "proposals": [
                {
                    "id": item.id,
                    "status": item.status.value,
                    "base_version_number": item.base_version_number,
                    "scope_day_indexes": item.scope_day_indexes,
                    "created_at": item.created_at.isoformat(),
                    "diff": item.diff.model_dump(mode="json"),
                }
                for item in proposals
                if item.collaboration_session_id is None
            ],
            "transport": transport,
            # 记忆影响点：前端据此说明"这条限制排除了哪些候选"，而不是只显示一段偏好文本。
            "memory_effects": state.get("memory_effects") or [],
            "evidence": [
                {
                    "id": ev.id,
                    "kind": ev.kind,
                    "title": ev.title,
                    "summary": ev.summary,
                    "status": ev.status.value,
                    "fact_type": ev.fact_type.value,
                    "source_name": ev.source_name,
                    "source_url": ev.source_url,
                    "retrieved_at": ev.retrieved_at.isoformat(),
                    "citation": ev.citation,
                    "stale": ev.stale,
                    "failure_code": ev.failure_code,
                    "failure_message": ev.failure_message,
                }
                for ev in evidence[-80:]
            ],
            "events_count": len(self.repo.list_events(trip_id, limit=2000)),
            "run": run,
            "memories": memory_view,
            "documents": documents,
            "config": self.settings.public_config(),
            "offline_demo": self.settings.offline_demo,
        }

    def list_trips(self) -> list[dict[str, Any]]:
        return [trip.model_dump(mode="json") for trip in self.repo.list_trips()]

    def events(self, trip_id: str, after_id: int | None = None) -> list[dict[str, Any]]:
        if not self.repo.get_trip(trip_id):
            raise NotFoundError(f"旅行不存在：{trip_id}")
        return [event.model_dump(mode="json") for event in self.repo.list_events(trip_id, after_id=after_id)]

    # ---------- documents ----------
    def add_document(
        self,
        trip_id: str,
        *,
        title: str,
        content: str,
        kind: str = "guide",
        source: str = "paste",
        published_at: date | None = None,
    ) -> dict[str, Any]:
        trip = self.repo.get_trip(trip_id)
        if not trip:
            raise NotFoundError(f"旅行不存在：{trip_id}")
        if len(content) > 200_000:
            raise InputError("文档过大，第一版限制 200,000 字符")
        doc = self.store.add_document(
            trip_id,
            title=title,
            content=content,
            kind=kind,
            source=source,
            published_at=published_at,
        )
        return {
            "id": doc.id,
            "title": doc.title,
            "chunk_count": doc.chunk_count,
            "version": doc.version,
            "index_status": doc.index_status,
            "published_at": doc.published_at.isoformat() if doc.published_at else None,
        }

    # ---------- memory ----------
    def list_memories(self) -> dict[str, Any]:
        """管理视图按生命周期分组；到期记录保留供用户修改或删除。"""
        current = datetime.now().replace(microsecond=0)
        pending = self.memory.list("pending")
        confirmed = self.memory.list("confirmed")
        return {
            "pending": [m.model_dump(mode="json") for m in pending if not m.expires_at or m.expires_at > current],
            "confirmed": [m.model_dump(mode="json") for m in confirmed if not m.expires_at or m.expires_at > current],
            "expired": [m.model_dump(mode="json") for m in [*pending, *confirmed] if m.expires_at and m.expires_at <= current],
            "rejected": [m.model_dump(mode="json") for m in self.memory.list("rejected")],
        }

    @staticmethod
    def _memory_data(body: MemoryCreateRequest) -> dict[str, Any]:
        """只转发允许的业务字段；所有者、状态和版本由服务端生成。"""
        return body.model_dump()

    def propose_memory(self, body: MemoryCreateRequest) -> dict[str, Any]:
        """兼容待确认建议入口，手动发起仍保持待确认语义。"""
        memory = self.memory.propose(**self._memory_data(body), source_kind="user_direct")
        return memory.model_dump(mode="json")

    def save_memory(self, body: MemoryCreateRequest) -> dict[str, Any]:
        """用户显式调用保存接口即为授权，直接形成生效记忆。"""
        memory = self.memory.save_direct(**self._memory_data(body))
        return memory.model_dump(mode="json")

    def get_memory(self, memory_id: str) -> dict[str, Any]:
        """读取单条记忆时在数据层按当前工作区身份过滤。"""
        memory = self.memory.get(memory_id)
        if not memory:
            raise NotFoundError("偏好不存在")
        return memory.model_dump(mode="json")

    def memory_history(self, memory_id: str) -> dict[str, Any]:
        """历史仅供追溯，显式标明旧版被哪个版本替代，不自动恢复旧偏好。"""
        current = self.memory.get(memory_id)
        if not current:
            raise NotFoundError("偏好不存在")
        return {
            "memory_id": memory_id,
            "current_version": current.version,
            "supersedes_version": current.supersedes_version,
            "revisions": [revision.model_dump(mode="json") for revision in self.memory.history(memory_id)],
        }

    def confirm_memory(self, memory_id: str) -> dict[str, Any]:
        memory = self.memory.confirm(memory_id)
        if not memory:
            raise NotFoundError("偏好不存在")
        return memory.model_dump(mode="json")

    def reject_memory(self, memory_id: str) -> dict[str, Any]:
        memory = self.memory.reject(memory_id)
        if not memory:
            raise NotFoundError("偏好不存在")
        return memory.model_dump(mode="json")

    def update_memory(self, memory_id: str, body: MemoryUpdateRequest) -> dict[str, Any]:
        """PATCH 只应用用户实际提交字段，并校验读取时的版本。"""
        changes = body.model_dump(exclude_unset=True, exclude={"expected_version"})
        memory = self.memory.update(memory_id, expected_version=body.expected_version, **changes)
        if not memory:
            raise NotFoundError("偏好不存在")
        return memory.model_dump(mode="json")

    def delete_memory(self, memory_id: str, expected_version: int | None = None) -> dict[str, Any]:
        if not self.memory.delete(memory_id, expected_version=expected_version):
            raise NotFoundError("偏好不存在")
        return {"deleted": True}

    def _title(self, req: TripRequirements) -> str:
        if req.origin_city and req.destination_city:
            return f"{req.origin_city} → {req.destination_city}"
        return "未命名旅行"


def _serialize_conditions(method):
    from functools import wraps
    @wraps(method)
    def call(self, *args, **kwargs):
        with self._condition_lock:
            return method(self, *args, **kwargs)
    return call

for _name in ("send_message", "update_requirements", "undo_conditions"):
    setattr(TripService, _name, _serialize_conditions(getattr(TripService, _name)))
