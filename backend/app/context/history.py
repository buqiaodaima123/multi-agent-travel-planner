"""交互历史只记录发生过什么；当前事实、授权及来源有效性仍由业务仓储决定。"""

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import json

from app.domain.models import new_id, now_local
from app.errors import InputError, NotFoundError


HISTORY_SCHEMA = """
CREATE TABLE IF NOT EXISTS interactions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    id TEXT NOT NULL UNIQUE,
    trip_id TEXT NOT NULL REFERENCES trips(id),
    run_id TEXT REFERENCES runs(id),
    parent_id TEXT REFERENCES interactions(id),
    kind TEXT NOT NULL,
    role TEXT NOT NULL,
    status TEXT NOT NULL,
    content_json TEXT NOT NULL,
    references_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_interactions_trip_seq ON interactions(trip_id, seq);
"""

_interaction = ContextVar("current_interaction", default=None)


def _expired(deadline):
    """按来源时间的时区比较有效期，兼容带 UTC 偏移的工具时间，禁止过期引用误判为有效。"""
    return bool(deadline and deadline <= (datetime.now(deadline.tzinfo) if deadline.tzinfo else now_local()))


def evidence_expired(evidence):
    """工具 stale/显式有效期阻止恢复；文档 stale 仍沿用原有“较旧主张”标记，不擅改资料生命周期。"""
    return _expired(evidence.valid_until) or (evidence.stale and evidence.kind != "document")


def current_interaction_id():
    """读取正在处理的输入，组装历史时排除本轮，防止把当前请求重复包装成旧历史。"""
    return _interaction.get()


@contextmanager
def interaction_scope(interaction_id):
    """把本轮输入关联到工具调用；不使用可被另一个请求覆盖的实例变量。"""
    token = _interaction.set(interaction_id)
    try:
        yield
    finally:
        _interaction.reset(token)


class InteractionHistory:
    """与业务库共用事务和权限；正文不写入截断式事件日志，也不自动加入模型上下文。"""

    def __init__(self, repo):
        """注入现有仓储，所有读取和写入先检查旅行所有权。"""
        self.repo = repo

    def append(self, trip_id, *, kind, role, content, run_id=None, parent_id=None,
               status="recorded", references=None):
        """只供服务端调用；来源引用单独保存，正文中的 role/confirmed 等字段没有授权效力。"""
        self.repo.require_trip(trip_id)
        identity = new_id("interaction")
        with self.repo.db.connect() as conn:
            if run_id and not conn.execute("SELECT 1 FROM runs WHERE id=? AND trip_id=?", (run_id, trip_id)).fetchone():
                raise NotFoundError("运行不存在或不属于本次旅行")
            if parent_id and not conn.execute("SELECT 1 FROM interactions WHERE id=? AND trip_id=?", (parent_id, trip_id)).fetchone():
                raise NotFoundError("交互不存在或不属于本次旅行")
            conn.execute("""INSERT INTO interactions
                (id,trip_id,run_id,parent_id,kind,role,status,content_json,references_json,created_at)
                VALUES (?,?,?,?,?,?,?,?,?,?)""", (identity, trip_id, run_id, parent_id, kind, role, status,
                json.dumps(content, ensure_ascii=False), json.dumps(references or [], ensure_ascii=False), now_local().isoformat()))
        return identity

    def list(self, trip_id, *, after_seq=0, limit=100):
        """按稳定序号分页；旧证据只返回引用及实时有效性，绝不从历史复制被撤回的正文。"""
        self.repo.require_trip(trip_id)
        if after_seq < 0 or not 1 <= limit <= 200:
            raise InputError("历史分页要求 after_seq>=0，1<=limit<=200")
        with self.repo.db.connect() as conn:
            rows = conn.execute("SELECT * FROM interactions WHERE trip_id=? AND seq>? ORDER BY seq LIMIT ?",
                                (trip_id, after_seq, limit + 1)).fetchall()
        items = []
        for row in rows[:limit]:
            item = dict(row)
            item["content"] = json.loads(item.pop("content_json"))
            item["references"] = [self._reference(trip_id, ref) for ref in json.loads(item.pop("references_json"))]
            # 任何历史处理结果都是观察记录；调用者必须重新走当前业务核验，不能恢复积极结论。
            item["historical_only"] = True
            items.append(item)
        return {"items": items, "next_after_seq": items[-1]["seq"] if items else after_seq,
                "has_more": len(rows) > limit}

    def recent_messages(self, trip_id, limit=6):
        self.repo.require_trip(trip_id)
        with self.repo.db.connect() as conn:
            rows = conn.execute("SELECT role,content_json FROM interactions WHERE trip_id=? AND kind IN ('user_request','condition_reply') AND id != ? ORDER BY seq DESC LIMIT ?",
                                (trip_id, current_interaction_id() or "", limit)).fetchall()
        return [{"role": row["role"], "message": json.loads(row["content_json"]).get("message", "")} for row in reversed(rows)]

    def _reference(self, trip_id, ref):
        """复用证据失效处理及版本仓储，保留缺失引用但不给它当前有效标签。"""
        kind, identity = ref["kind"], ref["id"]
        if kind == "evidence":
            resource = self.repo.get_evidence(identity)
            available = bool(resource and resource.trip_id == trip_id and not evidence_expired(resource)
                             and not resource.payload.get("source_unavailable"))
            state = resource.status.value if available else "unavailable"
        elif kind == "memory":
            from app.memory.scope import current_owner
            resource = self.repo.get_memory(identity, owner_id=current_owner())
            available = bool(resource and resource.version == ref.get("version")
                             and resource.status.value == "confirmed"
                             and not _expired(resource.expires_at))
            state = resource.status.value if available else "unavailable"
        elif kind == "document":
            from app.auth import current_actor
            from app.retrieval.repository import KnowledgeRepository
            available = KnowledgeRepository(self.repo.db).reference_available(
                current_actor(), identity, ref["version"], trip_id=trip_id)
            state = "current" if available else "unavailable"
        elif kind == "version":
            resource = self.repo.get_version(identity)
            available = bool(resource and resource.trip_id == trip_id)
            state = resource.status.value if available else "unavailable"
        elif kind == "proposal":
            resource = self.repo.get_proposal(identity)
            available = bool(resource and resource.trip_id == trip_id)
            state = resource.status.value if available else "unavailable"
        else:
            available, state = False, "unavailable"
        return {**ref, "available": available, "current_status": state}

    def tool(self, trip_id, run_id, *, kind, call_id, content):
        """工具调用与结果共享调用 ID；失败和未知值不根据日志预览推断为成功。"""
        return self.append(trip_id, run_id=run_id, parent_id=_interaction.get(), kind=kind,
                           role="tool", content={"call_id": call_id, **content})
