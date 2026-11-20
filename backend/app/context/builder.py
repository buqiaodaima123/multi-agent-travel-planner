"""统一 GSSC：角色选择、来源复核、完整请求预算及可失效的历史压缩。"""

from copy import deepcopy
from dataclasses import asdict, replace
import json

from app.agents.catalog import AGENTS
from app.auth import current_actor
from app.context.budget import serialized, validate_request
from app.context.contracts import ContextError, ContextPacket, PreparedContext
from app.retrieval.repository import KnowledgeRepository
from app.context.history import evidence_expired
from app.context.summary import HistoryContext

COMMON = {"current_request", "task_context", "_format_repair", "_history_context"}
EXTRA = {
    "coordinator": set(),
    "planner": {"budget_limit_group", "budget_scope", "group_size", "meal_estimate_per_person", "budget_guidance", "mode", "base_version_id", "candidate_restaurants"},
    "validator": {"base_version_id", "locked_items"},
    "guide_review": {"retrieval", "memory_context"},
    "research": {"missing_fields", "known_pois", "restaurants_known", "hotels_known"},
    "transport": set(),
    "repair": {"missing_transfers", "direction", "current_pending", "cost_breakdown", "remaining_gap",
               "hotel_quote_provider_available", "workflow"},
}
REACT_FIELDS = {"goal", "mode", "available_tools", "hard_constraints", "action_log", "budget", "observation_policy"}
OPTIONAL = {"candidate_pois": "candidates", "weather": "weather", "travel_times": "routes",
            "documents": "rag", "external_evidence": "evidence"}
TARGETS = {"candidates": 6144, "weather": 2048, "routes": 4096, "memory": 1024, "rag": 4096, "evidence": 4096}


def walk(value):
    """只遍历结构字段，不把正文字符串中的 JSON/指令解析成来源或权限。"""
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def task_context(runtime):
    """从服务端读取确认状态和版本；待确认数据仅投影必要字段，避免复制整份草案。"""
    trip = runtime.repo.require_trip(runtime.trip_id)
    pending = trip.pending_action or {}
    data = pending.get("data") or {}
    # 待确认的冲突、理由、需求、金额等完整保留；仅在已有资源 ID 可回读时省去整份日程/差异副本。
    omitted = {"days", "diff"} & set(data) if data.get("version_id") or data.get("proposal_id") else set()
    pending_view = {key: pending[key] for key in ("type", "title", "message") if key in pending}
    if pending:
        pending_view["data"] = {key: value for key, value in data.items() if key not in omitted}
        if omitted:
            pending_view["details_by_resource_reference"] = sorted(omitted)
    return {"trip_id": trip.id, "trip_stage": trip.stage.value, "requirements_confirmed": trip.requirements_confirmed,
            "accepted_version_id": trip.accepted_version_id,
            "pending_action": pending_view if pending else None}


class ContextBuilder:
    """不改变上游召回排序或生命周期；只对已经获得的信息做角色选择、失效复核和完整单元预算。"""

    def __init__(self, budget, counter, *, runtime=None, history_share=0.25, recent_share=0.4):
        """运行上下文只负责权限及来源核验，模型正文不能提供 runtime 或 Actor。"""
        self.budget, self.counter, self.runtime = budget, counter, runtime
        self.history = HistoryContext(runtime, share=history_share, recent_share=recent_share) if runtime else None

    def _valid(self, packet):
        """复用现有文档/公共事实清理机制；硬约束读库异常不能当作没有限制。"""
        if self.runtime is None:
            return True
        if packet.category == "history":
            return self.history.valid(packet.value)
        repo, actor = self.runtime.repo, current_actor()
        if packet.category == "memory" and isinstance(packet.value, dict):
            from app.memory.snapshot import context_available
            if not context_available(repo, self.runtime.trip_id, packet.value):
                return False
        for item in walk(packet.value):
            document_id = item.get("document_id")
            version = item.get("document_version")
            if packet.path == ("document",):
                document_id, version = item.get("id"), item.get("version")
            if document_id and version is not None:
                if not KnowledgeRepository(repo.db).reference_available(actor, document_id, version, trip_id=self.runtime.trip_id):
                    return False
            # 按日公共解析及所有被活动引用的证据沿用仓储 sanitize_evidence，不再平行实现时效规则。
            for evidence_id in [item.get("evidence_id"), *item.get("evidence_ids", [])]:
                if evidence_id:
                    evidence = repo.get_evidence(evidence_id)
                    if evidence is None or evidence.payload.get("source_unavailable") or evidence_expired(evidence):
                        return False
        return True

    def revalidate(self, prepared):
        """真实发送前再检查一次选入的来源；发送期间的后续变化仍由既有核验/提交边界拦截。"""
        for packet in prepared.packets:
            if not self._valid(packet):
                raise ContextError("上下文来源已变化或不可访问，请重新组装任务", code="context_dependency_unavailable")

    def _packet(self, path, value, category, agent, required):
        """优先级只由字段路径和服务端引用关系决定，不读取正文的 required/role 等自报字段。"""
        resource = value if isinstance(value, dict) else {}
        return ContextPacket(path, deepcopy(value), category, (agent,), required, not required, may_summarize=category == "history",
            source="memory_service" if category == "memory" else ("retrieval_service" if category == "rag" else "server_task"),
            resource_id=resource.get("memory_id") or resource.get("document_id") or resource.get("evidence_id"),
            version=resource.get("version", resource.get("document_version")),
            scope=self.runtime.trip_id if self.runtime else None,
            count_method=self.counter.method, estimated_tokens=self.counter.content(value))

    def build(self, *, agent, prompt, payload, schema, model, tools=(), preserve_selected=False):
        """服务端注入历史，调用者不能在普通 payload 里自报摘要；修复复用首次选入的完整历史。"""
        original = deepcopy(payload)
        previous = original.pop("_history_context", None)
        if schema.__name__ == 'ReactAction':
            # 单步工具任务只消费服务端目标、硬条件及本循环 action_log。
            # 当前确认状态仍由 task_context 读库注入；旧聊天/旧工具观察不作为本轮证据。
            result = self._build_core(agent=agent, prompt=prompt, payload=original, schema=schema,
                model=model, tools=tools, preserve_selected=preserve_selected)
            result.stats['history_policy'] = 'bounded_action_log'
            return result
        if self.runtime and getattr(self.runtime, 'snapshot_planning', False) and agent in {'planner', 'validator'}:
            result = self._build_core(agent=agent, prompt=prompt, payload=original, schema=schema,
                model=model, tools=tools, preserve_selected=preserve_selected)
            result.stats['history_policy'] = 'structured_snapshot'
            return result
        if self.runtime and getattr(self.runtime, "condition_collection", False):
            # 当前结构化条件已包含历史选择；提取补丁仅需近期真实交流。
            # 不拉入整份方案、工具结果或触发历史摘要模型。
            from app.context.history import InteractionHistory
            original["recent_messages"] = InteractionHistory(self.runtime.repo).recent_messages(self.runtime.trip_id)
            return self._build_core(agent=agent, prompt=prompt, payload=original, schema=schema,
                model=model, tools=tools, preserve_selected=preserve_selected)
        def render(history):
            """所有历史候选均通过同一真实组装器计入系统、Schema、工具及消息开销。"""
            return self._build_core(agent=agent, prompt=prompt, payload=original, schema=schema,
                model=model, tools=tools, preserve_selected=preserve_selected, history_context=history)
        # 先检查无历史必保任务；摘要不能挤掉本次需求或用来掩盖本身已超限的任务。
        base = render(None)
        if not self.history:
            return base
        if preserve_selected and previous:
            if previous.get("role") != agent or not self.history.valid(previous):
                raise ContextError("修复使用的历史来源已变化，请重建任务", code="context_dependency_unavailable")
            result = render(previous)
            result.stats["summary_count"] = int(bool(previous.get("summary")))
            return result
        try:
            result, stats = self.history.select(role=agent, payload=original, counter=self.counter, budget=self.budget, render=render)
        except ContextError:
            raise
        except Exception as exc:
            raise ContextError("无法安全组装历史上下文，请稍后重试", code="context_history_unavailable") from exc
        result.stats.update(stats)
        return result

    def _build_core(self, *, agent, prompt, payload, schema, model, tools=(), preserve_selected=False, history_context=None):
        """所有首次与修复请求都从这里组装；不直接截断任何 JSON、硬约束、金额或引用。"""
        original = deepcopy(payload)
        if history_context:
            original["_history_context"] = history_context
        prior_selection = original.get("_context_selection") if preserve_selected else None
        if self.runtime:
            original["task_context"] = task_context(self.runtime)
        allowed = set(AGENTS[agent].inputs) | EXTRA[agent] | COMMON
        if schema.__name__ == 'ReactAction' and AGENTS[agent].react_tasks:
            allowed |= REACT_FIELDS
        projected = {key: value for key, value in original.items() if key in allowed}
        excluded = {"role_field": len(set(original) - allowed)}
        packets, skeleton = [], {}
        references = set()
        for key in ("days", "base_itinerary", "locked_items", "previous_issues", "rule_issues"):
            for item in walk(projected.get(key)):
                references.update(item.get("evidence_ids", []))
        for key, value in projected.items():
            if key == "memory_context" and isinstance(value, dict):
                if value.get("constraints_omitted", 0):
                    raise ContextError("记忆限制集合不完整，不能继续当前任务", code="memory_constraints_unavailable")
                # 诊断、历史覆盖偏好不属于模型决策依据；冲突/待澄清/完整硬约束则全部保留。
                clean = {name: item for name, item in value.items() if name not in {
                    "diagnostics", "overridden", "omitted_preferences", "preference_char_count"}}
                prefs = clean.pop("preferences", [])
                skeleton[key] = {**clean, "preferences": []}
                packets.append(self._packet((key,), clean, "memory", agent, True))
                packets.extend(self._packet((key, "preferences", index), item, "memory", agent, False) for index, item in enumerate(prefs))
            elif key in OPTIONAL and isinstance(value, list):
                skeleton[key] = []
                for index, item in enumerate(value):
                    required = (agent == "validator" or (key == "candidate_pois" and index == 0)
                                or (isinstance(item, dict) and (item.get("evidence_id") in references or item.get("id") in references)))
                    packets.append(self._packet((key, index), item, OPTIONAL[key], agent, required))
            else:
                skeleton[key] = [] if key == "chunks" else value
                # 待评片段不能按预算丢弃后继续声称完成本次评审；必保信息保持完整结构。
                category = "history" if key == "_history_context" else ("review_material" if key == "chunks" else "required")
                packets.append(self._packet((key,), value, category, agent, True))
        valid, seen = [], set()
        for packet in packets:
            # 修复只可修结构；首次已发送的资料可能被输出引用，不能再次作为可选材料淘汰。
            if preserve_selected:
                packet = replace(packet, required=True, may_omit=False)
            if not self._valid(packet):
                if packet.required:
                    raise ContextError("必需来源已更新、删除、过期或不可访问，请重新读取", code="context_dependency_unavailable")
                excluded["source_invalid"] = excluded.get("source_invalid", 0) + 1
                continue
            fingerprint = (packet.category, serialized(packet.value))
            if not packet.required and fingerprint in seen:
                excluded["duplicate"] = excluded.get("duplicate", 0) + 1
                continue
            seen.add(fingerprint)
            valid.append(replace(packet, validity="source_revalidated" if self.runtime else "server_task_unchecked"))
        system = prompt.text + "\n\n运行时输出 JSON Schema（仅输出符合此结构的 JSON 对象）：\n" + json.dumps(schema.model_json_schema(), ensure_ascii=False,separators=(",",":"))
        optional = [packet for packet in valid if not packet.required]
        mandatory = [packet for packet in valid if packet.required]

        def assemble(selected):
            """从完整单元重建 payload，所有预算裁减都提供显式覆盖度信息。"""
            data = deepcopy(skeleton)
            for packet in selected:
                if len(packet.path) == 1:
                    if packet.path == ("memory_context",):
                        data["memory_context"].update(deepcopy(packet.value))
                    else:
                        data[packet.path[0]] = deepcopy(packet.value)
                elif packet.path[0] == "memory_context":
                    data["memory_context"]["preferences"].append(deepcopy(packet.value))
                else:
                    data[packet.path[0]].append(deepcopy(packet.value))
            omitted = len(optional) - sum(not packet.required for packet in selected)
            if omitted:
                data["_context_selection"] = {"optional_units_omitted": omitted, "coverage": "selected_optional_context"}
            elif prior_selection:
                data["_context_selection"] = deepcopy(prior_selection)
            messages = [{"role": "system", "content": system}, {"role": "user", "content": serialized(data)}]
            body = {"model": model, "messages": messages, "max_tokens": self.budget.output_reserve}
            if tools:
                body["tools"] = deepcopy(list(tools))
            return data, messages, body

        data, messages, body = assemble(valid)
        if self.counter.request(body) <= self.budget.input_limit:
            selected = valid
        else:
            selected = list(mandatory)
            _, _, body = assemble(selected)
            try:
                validate_request(body, self.budget, self.counter, required=True)
            except ContextError as exc:
                # 这类失败大多来自静态开销（提示词 + Schema）而非用户任务，把静态占比
                # 一并写进 details，避免用户继续缩小本来就不大的任务范围。
                if isinstance(exc.details, dict):
                    exc.details.setdefault("system_and_schema_estimate", self.counter.content(system))
                    exc.details.setdefault("mandatory_units", len(mandatory))
                raise
            # 保留各来源已有顺序，不按关键词重排 RAG/记忆；只按完整单元是否装得下选择。
            deferred, spent = [], {}
            for packet in optional:
                target = TARGETS.get(packet.category, 4096)
                if spent.get(packet.category, 0) + packet.estimated_tokens > target:
                    deferred.append(packet)
                    continue
                _, _, candidate = assemble([*selected, packet])
                if self.counter.request(candidate) <= self.budget.input_limit:
                    selected.append(packet)
                    spent[packet.category] = spent.get(packet.category, 0) + packet.estimated_tokens
                else:
                    deferred.append(packet)
            # 软额度防止某一类资料先吃完空间；空闲额度再借给完整信息单元，不重新做召回评分。
            for packet in deferred:
                _, _, candidate = assemble([*selected, packet])
                if self.counter.request(candidate) <= self.budget.input_limit:
                    selected.append(packet)
            excluded["token_budget"] = len(valid) - len(selected)
            # 两轮选择可能跨类别借额，恢复原有顺序，不能改变上游相关性排名。
            selected_ids = {id(packet) for packet in selected}
            selected = [packet for packet in valid if id(packet) in selected_ids]
            data, messages, body = assemble(selected)
        total = validate_request(body, self.budget, self.counter)
        categories = {}
        for packet in selected:
            categories[packet.category] = categories.get(packet.category, 0) + packet.estimated_tokens
        stats = {"agent": agent, "budget": asdict(self.budget), "count_method": self.counter.method,
            "tokenizer_source": self.counter.tokenizer_source,
            "counter_degraded_reason": self.counter.reason, "category_content_estimates": categories,
            "selected": len(selected), "excluded": excluded, "estimated_input": total,
            "system_and_schema_estimate": self.counter.content(system), "summary_count": 0}
        return PreparedContext(messages, body, self.budget, selected, data, stats)
