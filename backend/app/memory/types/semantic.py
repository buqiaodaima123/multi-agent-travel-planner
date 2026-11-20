"""语义偏好记忆的生命周期模块。

协调 Agent 只能提出建议；用户通过确认接口或明确的手动保存入口使记忆生效。
存储由 Repository 管理，偏好类型的规则在这里实现；MemoryService 负责统一入口。
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from pydantic import ValidationError

from app.domain.models import (
    MemoryConditions,
    MemoryScope,
    MemoryStatus,
    MemoryStrength,
    PreferenceMemory,
    now_local,
)
from app.errors import ConflictError, InputError
from app.memory.contracts import MemoryContext
from app.memory.policy import check_conflicts, same_candidate
from app.memory.retrieval import applicability
from app.memory.scope import current_owner
from app.storage.db import Repository

KEY_LABELS = {
    "pace": "节奏偏好",
    "interest": "兴趣偏好",
    "hotel_area": "住宿区域偏好",
    "transport": "交通偏好",
    "diet": "饮食偏好",
}


class SemanticPreferenceMemory:
    """在单用户本地工作区管理记忆；owner_id 由服务端注入，API 不接受该字段。"""

    def __init__(self, repo: Repository, *, owner_id: str | None = None) -> None:
        self.repo = repo
        self._owner_id = owner_id

    @property
    def owner_id(self) -> str:
        """显式 owner 优先；否则使用当前请求的工作区（多工作区隔离见 memory/scope.py）。"""
        return self._owner_id or current_owner()

    def _record(self, **data: Any) -> PreferenceMemory:
        """统一验证手动保存与模型建议，避免不完整范围降级成全局记忆。"""
        try:
            return PreferenceMemory.model_validate({**data, "owner_id": self.owner_id})
        except ValidationError as exc:
            raise InputError(f"记忆字段不合法：{exc}") from exc

    def _check_source_trip(self, trip_id: str | None, scope: MemoryScope, scope_value: str) -> None:
        """来源和适用旅行都必须真实存在，不能让传入的字符串成为伪来源。"""
        if trip_id and not self.repo.get_trip(trip_id):
            raise InputError("记忆来源旅行不存在")
        if scope == MemoryScope.TRIP and not self.repo.get_trip(scope_value):
            raise InputError("记忆适用旅行不存在")

    def _prepare(
        self,
        *,
        key: str,
        value: str,
        source_text: str,
        trip_id: str | None,
        status: MemoryStatus,
        source_kind: str,
        subject: str = "self",
        scope: MemoryScope = MemoryScope.GLOBAL,
        scope_value: str = "",
        conditions: MemoryConditions | None = None,
        strength: MemoryStrength = MemoryStrength.PREFERENCE,
        expires_at: datetime | None = None,
        source_run_id: str | None = None,
    ) -> PreferenceMemory:
        """建立一条原子记忆；source trip 与适用 scope 由两个字段表达。"""
        key, value = key.strip(), value.strip()
        subject, scope_value = subject.strip(), scope_value.strip()
        memory = self._record(
            key=key, value=value, source_text=source_text.strip(), trip_id=trip_id,
            status=status, source_kind=source_kind, subject=subject, scope=scope,
            scope_value=scope_value, conditions=conditions or MemoryConditions(),
            strength=strength, expires_at=expires_at,
            source_run_id=source_run_id,
            confirmed_at=now_local() if status == MemoryStatus.CONFIRMED else None,
        )
        if memory.expires_at and memory.expires_at <= now_local():
            raise InputError("记忆有效期必须在将来")
        self._check_source_trip(trip_id, memory.scope, memory.scope_value)
        if source_run_id:
            run = self.repo.get_run(source_run_id)
            if not run or run["trip_id"] != trip_id:
                raise InputError("记忆来源运行不存在或不属于来源旅行")
        return memory

    def propose(
        self, *, key: str, value: str, source_text: str, trip_id: str | None,
        source_kind: str = "agent_suggestion", subject: str = "self",
        scope: MemoryScope = MemoryScope.GLOBAL, scope_value: str = "",
        conditions: MemoryConditions | None = None,
        strength: MemoryStrength = MemoryStrength.PREFERENCE,
        expires_at: datetime | None = None,
        source_run_id: str | None = None,
    ) -> PreferenceMemory:
        """模型或用户提出候选；重复的待确认建议复用原记录，不增加噪声。"""
        candidate = self._prepare(
            key=key, value=value, source_text=source_text, trip_id=trip_id,
            status=MemoryStatus.PENDING, source_kind=source_kind, subject=subject,
            scope=scope, scope_value=scope_value, conditions=conditions,
            strength=strength, expires_at=expires_at, source_run_id=source_run_id,
        )
        # 候选去重也在写事务内完成，避免并发提取产生相同的待确认条目。
        with self.repo.memory_transaction() as tx:
            for existing in tx.list_memories("pending", owner_id=self.owner_id):
                if existing.expires_at and existing.expires_at <= now_local():
                    continue
                if same_candidate(existing, candidate):
                    return existing
            return tx.add_memory(candidate)

    def save_direct(self, **data: Any) -> PreferenceMemory:
        """用户明确点击“记住”时直接生效；Agent 不持有此入口。"""
        candidate = self._prepare(status=MemoryStatus.CONFIRMED, source_kind="user_direct", **data)
        with self.repo.memory_transaction() as tx:
            check_conflicts(candidate, tx.list_memories("confirmed", owner_id=self.owner_id), at=now_local())
            return tx.add_memory(candidate)

    def confirm(self, memory_id: str) -> PreferenceMemory | None:
        """只有 pending 可以确认；版本条件写入防止旧建议覆盖用户新编辑。"""
        with self.repo.memory_transaction() as tx:
            current = tx.get_memory(memory_id, owner_id=self.owner_id)
            if not current:
                return None
            if current.status == MemoryStatus.CONFIRMED:
                return current
            if current.status != MemoryStatus.PENDING:
                raise ConflictError("该建议已处理，不能再次确认")
            if current.expires_at and current.expires_at <= now_local():
                raise ConflictError("该建议已过期，不能确认")
            updated = current.model_copy(deep=True)
            updated.status = MemoryStatus.CONFIRMED
            updated.confirmed_at = now_local()
            check_conflicts(updated, tx.list_memories("confirmed", owner_id=self.owner_id), at=now_local())
            return tx.update_memory(updated, expected_version=current.version)

    def reject(self, memory_id: str) -> PreferenceMemory | None:
        """拒绝只针对尚未生效的建议，已确认记忆由修改或删除接口处理。"""
        with self.repo.memory_transaction() as tx:
            current = tx.get_memory(memory_id, owner_id=self.owner_id)
            if not current:
                return None
            if current.status == MemoryStatus.REJECTED:
                return current
            if current.status != MemoryStatus.PENDING:
                raise ConflictError("该记忆已经生效，请使用修改或删除")
            updated = current.model_copy(deep=True)
            updated.status = MemoryStatus.REJECTED
            return tx.update_memory(updated, expected_version=current.version)

    def update(self, memory_id: str, *, expected_version: int, **changes: Any) -> PreferenceMemory | None:
        """用户编辑生成新的内容版本，旧内容与旧来源在同一事务中归档。"""
        editable = {"key", "value", "subject", "scope", "scope_value", "conditions", "strength", "expires_at"}
        if not changes or set(changes) - editable:
            raise InputError("必须提供允许修改的偏好字段")
        with self.repo.memory_transaction() as tx:
            current = tx.get_memory(memory_id, owner_id=self.owner_id)
            if not current:
                return None
            if current.status != MemoryStatus.CONFIRMED:
                raise ConflictError("只有已生效的记忆可以修改")
            if current.version != expected_version:
                raise ConflictError("记忆已更新，请刷新后再修改")
            # PATCH 根据字段是否提交来更新，expires_at=null 明确表示取消有效期。
            patch = dict(changes)
            for field in ("key", "value", "subject", "scope_value"):
                if field in patch and patch[field] is not None:
                    patch[field] = patch[field].strip()
            updated = self._record(**{**current.model_dump(), **patch})
            if updated.expires_at and updated.expires_at <= now_local():
                raise InputError("过期时间必须在将来")
            self._check_source_trip(updated.trip_id, updated.scope, updated.scope_value)
            if all(getattr(updated, field) == getattr(current, field) for field in editable):
                return current
            check_conflicts(updated, tx.list_memories("confirmed", owner_id=self.owner_id), at=now_local())
            # 编辑输入不是新聊天消息：如实保存用户提交的字段，不伪造一条用户原话。
            # 原始消息与来源运行保留在旧快照中，当前来源明确标记为 user_edit。
            updated.source_kind = "user_edit"
            updated.source_text = json.dumps(patch, ensure_ascii=False, default=str)
            updated.source_run_id = None
            updated.confirmed_at = now_local()
            return tx.update_memory(updated, expected_version=current.version, archive_previous=True)

    def delete(self, memory_id: str, *, expected_version: int | None = None) -> bool:
        """删除当前记录及全部替代快照，防止旧内容通过历史入口再次被读出。"""
        with self.repo.memory_transaction() as tx:
            current = tx.get_memory(memory_id, owner_id=self.owner_id)
            if not current:
                return False
            if expected_version is not None and current.version != expected_version:
                raise ConflictError("记忆已更新，请刷新后再删除")
            deleted = tx.delete_memory(memory_id, owner_id=self.owner_id, expected_version=current.version)
            if not deleted:
                raise ConflictError("记忆已被其他操作更新，请刷新后重试")
            return True

    def active_records(
        self, *, trip_id: str | None = None, destination_city: str = "",
        party: str | None = None, purpose: str | None = None,
    ) -> list[PreferenceMemory]:
        """确定性适用性过滤（无澄清通道的调用方使用）。

        与检索共用 `applicability()`，避免两份实现漂移；区别只在"条件未知"的处理：
        这里**保守地排除**（没有地方可以问用户），而检索会把它们放进 needs_context。
        条件未知时不把“带父母出行”偷换成所有旅行，也不把同伴记忆归给用户。
        """
        context = MemoryContext(
            trip_id=trip_id,
            destination_city=destination_city or "",
            conditions=MemoryConditions(party=party, purpose=purpose),
        )
        active: list[PreferenceMemory] = []
        for memory in self.repo.list_memories("confirmed", owner_id=self.owner_id):
            if memory.expires_at and memory.expires_at <= now_local():
                continue
            _, missing, rejection = applicability(memory, context)
            if rejection is not None or missing:
                continue
            active.append(memory)
        return active

    def active_texts(self, **context: Any) -> list[str]:
        """向现有 Agent 提供安全兼容的文本；下一步再加任务化检索结果。"""
        return [
            f"{('明确限制（' + KEY_LABELS.get(memory.key, memory.key) + '）' if memory.strength == MemoryStrength.CONSTRAINT else KEY_LABELS.get(memory.key, memory.key))}：{memory.value}"
            for memory in self.active_records(**context)
        ]
