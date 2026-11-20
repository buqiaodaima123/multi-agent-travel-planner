"""可失效的结构化摘要：确定性压缩业务事件，不生成新事实或猜测用户授权。"""

from copy import deepcopy
from hashlib import sha256
import json

from app.auth import current_actor
from app.context.budget import serialized
from app.context.contracts import ContextError
from app.context.history import InteractionHistory, current_interaction_id, _expired
from app.domain.models import new_id, now_local
from app.memory.scope import current_owner
from app.memory.snapshot import source_fingerprint


SUMMARY_SCHEMA = """
CREATE TABLE IF NOT EXISTS context_summaries (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id),
    memory_owner TEXT NOT NULL,
    role TEXT NOT NULL,
    version INTEGER NOT NULL,
    first_seq INTEGER NOT NULL,
    last_seq INTEGER NOT NULL,
    source_ids_json TEXT NOT NULL,
    source_digest TEXT NOT NULL,
    dependency_digest TEXT NOT NULL,
    body_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'valid',
    invalid_reason TEXT,
    strategy TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(trip_id,role,version)
);
CREATE INDEX IF NOT EXISTS idx_context_summary_trip ON context_summaries(trip_id,role,status,last_seq);
"""
STRATEGY = "structured_events_1"


def digest(value):
    """只记录稳定摘要指纹，日志中不输出原始聊天、记忆或资料正文。"""
    return sha256(serialized(value).encode()).hexdigest()


def unique(entries):
    """按完整结构去重并合并覆盖 ID；相同文本在不同确认对象上不会被错误合并。"""
    result = {}
    for entry in entries:
        value = {key: item for key, item in entry.items() if key != "source_ids"}
        identity = serialized(value)
        if identity not in result:
            result[identity] = {**deepcopy(value), "source_ids": []}
        result[identity]["source_ids"].extend(entry["source_ids"])
    return list(result.values())


def structured_summary(units):
    """按可信事件种类归类，原始用户语义完整保留；只消除重复结构，不做自由文本改写。

    提交动作与执行结果始终分开。金额、未知值、预约标记及局部范围不推断、不截断；
    旧状态观察不恢复为当前事实。此压缩器不调用模型，因而没有额外摘要请求或隐含授权。
    """
    sections = {name: [] for name in ("current_goal", "user_decisions", "system_suggestions", "pending_items",
                                     "cancelled_or_replaced", "unresolved_issues", "state_observations")}
    source_ids, references, ref_sources = [], [], {}
    for unit in units:
        source_ids.extend(unit["source_ids"])
        references.extend(unit["references"])
        for reference in unit["references"]:
            ref_sources.setdefault(serialized(reference), []).extend(unit["source_ids"])
        outcomes = [item for item in unit["events"] if item["kind"] in {"workflow_result", "requirements_update"}]
        for event in unit["events"]:
            kind, content, identity = event["kind"], event["content"], event["id"]
            entry = {"kind": kind, "content": content, "source_ids": [identity]}
            if kind in {"user_request", "user_requirements_patch"}:
                sections["current_goal"].append(entry)
            elif kind == "user_decision":
                sections["user_decisions"].append({**entry, "authorization": "submitted_only",
                    "observed_result_ids": [item["id"] for item in outcomes if item["parent_id"] == identity]})
            elif kind == "system_suggestion":
                sections["system_suggestions"].append(entry)
                if content.get("questions") or content.get("requires_user_confirmation"):
                    sections["pending_items"].append({"source_ids": [identity], "historical_pending": content})
            elif kind in {"workflow_result", "requirements_update"}:
                # 需求快照常被每个节点重复保存；当前完整需求由必保区提供，历史仅留变化及结果。
                observed = {key: value for key, value in content.items() if key not in {"requirements", "memory_source_snapshot"}}
                sections["state_observations"].append({"kind": kind, "status": event["status"],
                                                       "content": observed, "source_ids": [identity]})
                if (content.get("outcome") or {}).get("action") in {"cancelled", "conflict"}:
                    sections["cancelled_or_replaced"].append(entry)
                if event["status"] == "failed" or content.get("error_code"):
                    sections["unresolved_issues"].append({"status": event["status"], "content": observed, "source_ids": [identity]})
            elif kind in {"tool_call", "tool_result"}:
                # 把调用/结果作为同一业务信息单元保存，不能只留成功消息或截掉失败信息。
                continue
            else:
                sections["unresolved_issues"].append(entry)
        tools = [item for item in unit["events"] if item["kind"] in {"tool_call", "tool_result"}]
        if tools:
            sections["state_observations"].append({"tool_exchange": [
                {"kind": item["kind"], "status": item["status"], "content": item["content"]} for item in tools],
                "source_ids": [item["id"] for item in tools]})
        if not outcomes and any(item["kind"].startswith("user_") for item in unit["events"]):
            sections["unresolved_issues"].append({"processing_status": "no_observed_outcome", "source_ids": unit["source_ids"]})
    refs = list({serialized(ref): ref for ref in references}.values())
    sections["cancelled_or_replaced"].extend({"reference": ref, "source_ids": ref_sources[serialized(ref)]} for ref in refs
                                              if ref.get("current_status") in {"superseded", "cancelled", "rejected", "conflict"})
    return {"strategy": STRATEGY, "historical_only": True, **{key: unique(value) for key, value in sections.items()},
            "sources": {"interaction_ids": source_ids, "references": refs},
            "goal_scope": "goals_in_covered_history_current_task_is_authoritative"}


class HistoryContext:
    """按角色选取完整交互、按 token 压力压缩，并在每次使用与发送前检查派生依赖。"""

    def __init__(self, runtime, *, share=0.25, recent_share=0.4):
        """软额度只控制历史分配；硬约束与输出契约由既有构建器独立保留。"""
        self.runtime, self.repo, self.trip_id = runtime, runtime.repo, runtime.trip_id
        self.history = InteractionHistory(self.repo)
        self.share, self.recent_share = share, recent_share

    def rows(self):
        """读取同一旅行的全部事件并复用来源可用性校验，禁止只取固定条数冒充完整历史。"""
        # 身份拒绝维持既有 404，不将越权伪装成存储故障或让评审走降级分支。
        self.repo.require_trip(self.trip_id)
        result, cursor = [], 0
        while True:
            try:
                page = self.history.list(self.trip_id, after_seq=cursor, limit=200)
            except Exception as exc:
                raise ContextError("无法读取完整交互历史，请稍后重试", code="context_history_unavailable") from exc
            result.extend(page["items"])
            if not page["has_more"]:
                return result
            cursor = page["next_after_seq"]

    def dependencies(self, rows):
        """旅行条件/确认对象、记忆集合及引用内容共同决定有效性，包含空集合中新出现的限制。

        源内容仅参与哈希，不复制到日志或摘要。记忆到期虽可能不改版本，也必须改变依赖；
        同 ID 工具证据被刷新、来源被撤回或发生冲突时，都不能复用旧的积极观察。
        """
        trip = self.repo.require_trip(self.trip_id)
        try:
            records = self.repo.list_memories(owner_id=current_owner())
        except Exception as exc:
            raise ContextError("无法核对摘要依赖的记忆集合", code="memory_constraints_unavailable") from exc
        refs = []
        for row in rows:
            for ref in row["references"]:
                current = self.history._reference(self.trip_id, ref)
                evidence = self.repo.get_evidence(ref["id"]) if ref["kind"] == "evidence" else None
                refs.append({"reference": current, "evidence_digest": digest(evidence.model_dump(mode="json")) if evidence else None})
        return digest({"actor": current_actor().user_id, "memory_owner": current_owner(), "trip_id": self.trip_id,
            "requirements": trip.requirements.model_dump(mode="json"), "confirmed": trip.requirements_confirmed,
            "accepted": trip.accepted_version_id, "pending": trip.pending_action,
            "memory_set": source_fingerprint(records), "expired_memory_ids": sorted(item.id for item in records if _expired(item.expires_at)),
            "references": refs})

    def invalidate_stale(self, rows=None):
        """惰性失效同时用于调用入口和检查点恢复；不从摘要修改业务事实或用户偏好。"""
        rows = self.rows() if rows is None else rows
        by_id = {item["id"]: item for item in rows}
        self.repo.require_trip(self.trip_id)
        with self.repo.db.connect() as conn:
            cached = conn.execute("SELECT * FROM context_summaries WHERE trip_id=? AND memory_owner=? AND status='valid'",
                                  (self.trip_id, current_owner())).fetchall()
        stale = []
        for cache in cached:
            ids = json.loads(cache["source_ids_json"])
            sources = [by_id[identity] for identity in ids if identity in by_id]
            # 分区身份不同的摘要永不复用；不把另一个工作区的摘要正文载入当前上下文。
            reason = ("strategy_changed" if cache["strategy"] != STRATEGY else
                      "source_missing" if len(sources) != len(ids) else
                      "source_changed" if digest(sources) != cache["source_digest"] else
                      "dependency_changed" if self.dependencies(sources) != cache["dependency_digest"] else None)
            if reason:
                stale.append((reason, cache["id"], self.trip_id))
        if stale:
            with self.repo.db.connect() as conn:
                conn.executemany("UPDATE context_summaries SET status='invalid',invalid_reason=? WHERE id=? AND trip_id=?", stale)
        return len(stale)

    def units(self, rows, role, payload):
        """以父交互聚合完整轮次，再用资源/范围筛选；不靠关键词评分猜测任务相关性。"""
        by_id = {item["id"]: item for item in rows}
        def root(item):
            """输入、动作及工具共用根 ID，调用与结果不能被分页或裁剪拆开。"""
            seen = set()
            while item.get("parent_id") in by_id and item["id"] not in seen:
                seen.add(item["id"])
                item = by_id[item["parent_id"]]
            return item["id"]
        current = by_id.get(current_interaction_id())
        current_root = root(current) if current else None
        groups = {}
        for row in rows:
            groups.setdefault(root(row), []).append(row)
        selected, excluded = [], {"current_turn": 0, "role_or_scope": 0, "source_invalid": 0}
        scope = set(payload.get("scope_day_indexes") or [])
        base = payload.get("base_version_id")
        document = (payload.get("document") or {}).get("id")
        for identity, group in groups.items():
            if identity == current_root:
                excluded["current_turn"] += len(group)
                continue
            # 引用失效时剔除整个派生交互，避免原始输入与过时工具观察组合出新的积极结论。
            if any(not ref["available"] for row in group for ref in row["references"]):
                excluded["source_invalid"] += len(group)
                continue
            if role != "coordinator":
                relevant = False
                for row in group:
                    data = row["content"]
                    if role == "guide_review":
                        relevant |= any(ref["kind"] == "document" and ref["id"] == document for ref in row["references"])
                    else:
                        row_scope = set(data.get("scope_day_indexes") or (data.get("target") or {}).get("scope_day_indexes") or [])
                        row_base = data.get("base_version_id") or (data.get("target") or {}).get("base_version_id")
                        # 全局需求/确认是所有规划角色的公共背景；局部任务只取相同范围/基准。
                        relevant |= row["kind"] == "user_requirements_patch" or (
                            row["kind"] == "user_decision" and (data.get("target") or {}).get("type") == "requirements_confirmation")
                        relevant |= bool(base and (row_base == base or any(ref["kind"] == "version" and ref["id"] == base for ref in row["references"])))
                        relevant |= bool(scope and row_scope & scope and (not base or not row_base or row_base == base))
                if not relevant:
                    excluded["role_or_scope"] += len(group)
                    continue
            events = []
            for row in group:
                content = deepcopy(row["content"])
                # 历史需求快照不是另一套事实源；当前完整 requirements 已在必保区。
                # 明确用户输入和确认目标仍完整保留，未知字段及金额绝不进行字符串裁剪。
                if row["kind"] in {"workflow_result", "requirements_update"}:
                    content.pop("requirements", None)
                    content.pop("memory_source_snapshot", None)
                events.append({key: row[key] for key in ("id", "seq", "kind", "role", "status", "parent_id")} | {"content": content})
            refs = list({serialized(ref): ref for row in group for ref in row["references"]}.values())
            selected.append({"root_id": identity, "source_ids": [row["id"] for row in group], "references": refs, "events": events})
        # 在摘要之前消除语义结构完全相同的整轮副本。保留最新完整代表及全部源 ID，
        # 工具 call_id/结果或确认对象不同会产生不同指纹，不会合并不同的业务执行。
        deduplicated = {}
        excluded["duplicate_turns"] = 0
        for unit in selected:
            signature = serialized({"references": unit["references"], "events": [
                {key: event[key] for key in ("kind", "role", "status", "content")} for event in unit["events"]]})
            if signature in deduplicated:
                previous = deduplicated.pop(signature)
                unit["source_ids"] = previous["source_ids"] + unit["source_ids"]
                unit["equivalent_turn_ids"] = previous.get("equivalent_turn_ids", []) + [previous["root_id"]]
                excluded["duplicate_turns"] += 1
            deduplicated[signature] = unit
        return list(deduplicated.values()), excluded

    def summary(self, units, rows, role):
        """复用精确覆盖范围与依赖一致的派生记录；重建生成新版本，不覆盖旧追溯资料。"""
        membership = {identity for unit in units for identity in unit["source_ids"]}
        selected = [row for row in rows if row["id"] in membership]
        ids = [row["id"] for row in selected]
        source_hash, dependency_hash = digest(selected), self.dependencies(selected)
        with self.repo.db.connect() as conn:
            cache = conn.execute("""SELECT * FROM context_summaries WHERE trip_id=? AND role=? AND memory_owner=?
                AND source_digest=? AND dependency_digest=? AND strategy=? AND status='valid' ORDER BY version DESC LIMIT 1""",
                (self.trip_id, role, current_owner(), source_hash, dependency_hash, STRATEGY)).fetchone()
        if cache:
            return {"id": cache["id"], "version": cache["version"], "first_seq": cache["first_seq"],
                    "last_seq": cache["last_seq"], "body": json.loads(cache["body_json"])}, True
        try:
            body = structured_summary(units)
        except Exception as exc:
            raise ContextError("结构化摘要生成失败；未删除关键历史，请缩小任务范围或调整预算",
                               code="context_summary_failed") from exc
        # 生成过程中依赖发生变化时不写入可复用缓存，避免旧状态在新指纹下被标成有效。
        fresh = {row["id"]: row for row in self.rows()}
        current = [fresh[identity] for identity in ids if identity in fresh]
        if len(current) != len(selected) or digest(current) != source_hash or self.dependencies(current) != dependency_hash:
            raise ContextError("生成摘要期间来源已变化，请重新读取", code="context_dependency_unavailable")
        identity = new_id("summary")
        with self.repo.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            version = conn.execute("SELECT COALESCE(MAX(version),0)+1 FROM context_summaries WHERE trip_id=? AND role=?",
                                   (self.trip_id, role)).fetchone()[0]
            conn.execute("""INSERT INTO context_summaries
                (id,trip_id,memory_owner,role,version,first_seq,last_seq,source_ids_json,source_digest,dependency_digest,body_json,status,strategy,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,'valid',?,?)""", (identity, self.trip_id, current_owner(), role, version,
                selected[0]["seq"], selected[-1]["seq"], serialized(ids), source_hash, dependency_hash, serialized(body), STRATEGY, now_local().isoformat()))
        return {"id": identity, "version": version, "first_seq": selected[0]["seq"], "last_seq": selected[-1]["seq"], "body": body}, False

    def select(self, *, role, payload, counter, budget, render):
        """先投影/去重，再按完整轮次预算决定近期原文与较早摘要；不会按消息条数裁剪。"""
        rows = self.rows()
        invalidated = self.invalidate_stale(rows)
        units, excluded = self.units(rows, role, payload)
        if not units:
            return render(None), {"history_excluded": excluded, "summaries_invalidated": invalidated}
        # 同一完整交互可重复出现，保留来源覆盖 ID，但只发送一次相同的业务结构。
        membership = {identity for unit in units for identity in unit["source_ids"]}
        sources = [row for row in rows if row["id"] in membership]
        source_ids = [row["id"] for row in sources]
        anchor = {"role": role, "trip_id": self.trip_id, "source_ids": source_ids,
                  "source_digest": digest(sources), "dependency_digest": self.dependencies(sources)}
        raw = {**anchor, "recent_interactions": units, "summary": None, "historical_only": True}
        target = int(budget.input_limit * self.share)
        base_stats = {"history_excluded": excluded, "summaries_invalidated": invalidated,
                      "history_source_count": len(source_ids), "history_trigger_budget": target}
        try:
            full = render(raw)
        except ContextError as exc:
            if exc.code not in {"context_required_overflow", "context_input_overflow"}:
                raise
            full = None
        if full and counter.content(raw) <= target:
            return full, {**base_stats, "summary_count": 0, "recent_turn_count": len(units)}
        # 最近完整轮次至少保留一个；其他近期轮次按实际估算份额保留，不能拆开确认及工具结果。
        recent, spent = [], 0
        for unit in reversed(units):
            size = counter.content(unit)
            if recent and spent + size > target * self.recent_share:
                break
            recent.insert(0, unit)
            spent += size
        older = units[:len(units) - len(recent)]
        if not older:
            if full:
                return full, {**base_stats, "summary_count": 0, "history_degraded_reason": "one_indivisible_turn"}
            raise ContextError("最近完整交互与必保任务超过预算，不能拆分或丢弃确认信息", code="context_history_overflow")
        try:
            summary, reused = self.summary(older, rows, role)
            compact = {**anchor, "recent_interactions": recent, "summary": summary, "historical_only": True}
            prepared = render(compact)
        except ContextError as exc:
            if exc.code == "context_dependency_unavailable":
                raise
            if full:
                return full, {**base_stats, "summary_count": 0, "history_degraded_reason": exc.code}
            if exc.code == "context_summary_failed":
                raise
            raise ContextError("结构化压缩后仍超过预算；关键历史保持完整，请缩小任务或调整配置",
                               code="context_history_overflow") from exc
        if full and counter.content(compact) >= counter.content(raw):
            return full, {**base_stats, "summary_count": 0, "history_degraded_reason": "summary_not_smaller"}
        return prepared, {**base_stats, "summary_count": 1, "summary_reused": reused,
            "summary_id": summary["id"], "summary_version": summary["version"], "summary_first_seq": summary["first_seq"],
            "summary_last_seq": summary["last_seq"], "summaries_invalidated": invalidated,
            "history_source_count": len(source_ids), "recent_turn_count": len(recent), "history_trigger_budget": target,
            "history_count_before": counter.content(raw), "history_count_after": counter.content(compact)}

    def valid(self, context):
        """最终发送前复核原始覆盖记录与当前依赖；修复调用和恢复请求不能借用旧摘要绕过校验。"""
        if context.get("trip_id") != self.trip_id:
            return False
        rows = {row["id"]: row for row in self.rows()}
        sources = [rows[identity] for identity in context["source_ids"] if identity in rows]
        if len(sources) != len(context["source_ids"]) or digest(sources) != context["source_digest"] or (
                self.dependencies(sources) != context["dependency_digest"]):
            self.invalidate_stale(list(rows.values()))
            return False
        summary = context.get("summary")
        if summary:
            with self.repo.db.connect() as conn:
                cached = conn.execute("SELECT * FROM context_summaries WHERE id=? AND trip_id=? AND role=? AND memory_owner=? AND status='valid'",
                    (summary["id"], self.trip_id, context["role"], current_owner())).fetchone()
            if not cached or cached["version"] != summary["version"] or json.loads(cached["body_json"]) != summary["body"]:
                return False
        return True
