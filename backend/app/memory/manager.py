"""Agent、工作流和用户界面的统一记忆入口。

当前先接入稳定偏好的语义记忆模块。任务工作状态仍由 LangGraph 持久化；
任务化检索通过结构化过滤、混合召回与关键词召回接入同一入口，调用方不依赖具体存储实现。

所有者（工作区）在**每次调用时**解析，而不是在构造时固定：工作流是进程级单例，
如果 owner 绑在构造参数上，所有请求会共用同一个记忆空间（见 `memory/scope.py`）。
"""

from __future__ import annotations

from typing import Any

from app.config import Settings
from app.domain.models import MemoryRevision, PreferenceMemory
from app.memory.contracts import MemoryQuery, MemoryResult
from app.memory.ranking import DEFAULT_RANKER, Ranker
from app.memory.retrieval import retrieve
from app.memory.scope import current_owner
from app.memory.types.semantic import SemanticPreferenceMemory
from app.memory.vector import VectorCache
from app.retrieval.embedding_provider import SiliconFlowEmbedder
from app.storage.db import Repository
from app.context.contracts import ContextError


class MemoryService:
    """负责分派记忆操作；具体类型的生命周期规则由对应模块决定。"""

    def __init__(
        self,
        repo: Repository,
        *,
        owner_id: str | None = None,
        settings: Settings | None = None,
        ranker: Ranker | None = None,
        vectors: VectorCache | None = None,
    ) -> None:
        # owner_id 只能由服务端指定（构造参数或请求上下文），API 请求体不能选择别人的记忆空间。
        self._owner_id = owner_id
        self.repo = repo
        self.semantic = SemanticPreferenceMemory(repo, owner_id=owner_id)
        # 排序权重与向量开关来自配置；测试可显式注入固定 Ranker。
        self.ranker = ranker or (Ranker.from_settings(settings) if settings is not None else DEFAULT_RANKER)
        if vectors is not None:
            self.vectors = vectors
        elif self.ranker.vector_enabled:
            # 独立测试未传 Settings 时保留哈希；应用工作流传入 Settings 后按配置选择。
            # 真实服务未配置/失败只降级到关键词，不悄悄改用哈希冒充语义成功。
            embedder = (SiliconFlowEmbedder(settings) if settings is not None
                        and settings.effective_embedding_provider == "siliconflow" else None)
            self.vectors = VectorCache(dim=self.ranker.vector_dim, embedder=embedder,
                                       max_entries=settings.memory_vector_cache_entries if settings is not None else 4096)
        else:
            self.vectors = None

    @property
    def owner_id(self) -> str:
        """显式指定的 owner 优先；否则读当前请求上下文，最后回退默认工作区。"""
        return self._owner_id or current_owner()

    def propose(self, **data: Any) -> PreferenceMemory:
        """协调 Agent 提交偏好建议，状态仍为待确认。"""
        return self.semantic.propose(**data)

    def save_direct(self, **data: Any) -> PreferenceMemory:
        """用户显式保存长期偏好时直接生效。"""
        return self.semantic.save_direct(**data)

    def confirm(self, memory_id: str) -> PreferenceMemory | None:
        """把用户确认的语义偏好建议转为生效记录。"""
        return self.semantic.confirm(memory_id)

    def reject(self, memory_id: str) -> PreferenceMemory | None:
        """拒绝候选记忆，不影响既有已生效偏好。"""
        return self.semantic.reject(memory_id)

    def update(self, memory_id: str, *, expected_version: int, **changes: Any) -> PreferenceMemory | None:
        """编辑用户长期偏好，并检查提交时所见版本。"""
        updated = self.semantic.update(memory_id, expected_version=expected_version, **changes)
        if updated is not None and self.vectors is not None:
            # 内容变了，旧向量必须失效；缓存键本身含版本号，这里主动清理只是避免堆积。
            self.vectors.forget(memory_id)
        return updated

    def delete(self, memory_id: str, *, expected_version: int | None = None) -> bool:
        """删除记忆正文；删除后即不能被数据库读出，也不会被索引召回。"""
        deleted = self.semantic.delete(memory_id, expected_version=expected_version)
        if deleted and self.vectors is not None:
            self.vectors.forget(memory_id)
        return deleted

    def get(self, memory_id: str) -> PreferenceMemory | None:
        """按当前工作区身份读取单条记忆。"""
        return self.repo.get_memory(memory_id, owner_id=self.owner_id)

    def list(self, status: str | None = None) -> list[PreferenceMemory]:
        """列出当前工作区的偏好；已拒绝记录仅供用户查看。"""
        return self.repo.list_memories(status, owner_id=self.owner_id)

    def history(self, memory_id: str) -> list[MemoryRevision]:
        """只返回被用户编辑替代的内容版本，历史记录不参与有效偏好读取。"""
        return self.repo.memory_history(memory_id, owner_id=self.owner_id)

    def search(self, query: MemoryQuery) -> MemoryResult:
        """每次先从当前所有者空间读生效版本，再执行混合检索；历史快照不参与。

        SQL 预过滤按 owner/status/subject/范围收窄，但**保留"上下文未知"的记录**，
        让检索层把它们归入 needs_context 并生成澄清问题。
        """
        try:
            records = self.repo.list_memories_for_retrieval(
                owner_id=self.owner_id, trip_id=query.context.trip_id,
                destination_city=query.context.destination_city, subjects=tuple(query.context.subjects))
        except Exception as exc:
            # Embedding 降级不影响结构化限制，但基础记录读失败时不能继续假设“没有限制”。
            raise ContextError("无法读取适用的记忆限制，请稍后重试", code="memory_constraints_unavailable") from exc
        result = retrieve(records, query, ranker=self.ranker, vectors=self.vectors)
        from app.memory.snapshot import source_fingerprint
        result.source_snapshot = {"trip_id": query.context.trip_id, "destination_city": query.context.destination_city,
                                  "subjects": list(query.context.subjects), "fingerprint": source_fingerprint(records)}
        return result

    def active_records(self, **context: Any) -> list[PreferenceMemory]:
        """先执行语义偏好的确定性适用性过滤。"""
        return self.semantic.active_records(**context)

    def active_texts(self, **context: Any) -> list[str]:
        """为现有 Agent 提供过渡期文本输入（不参与排序，仅兼容旧调用）。"""
        return self.semantic.active_texts(**context)
