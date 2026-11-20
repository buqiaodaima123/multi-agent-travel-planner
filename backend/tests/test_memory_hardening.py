"""阶段 3.1 / 3.2 / 3.5 回归：迁移、上限、诊断、工作区、别名、向量与降级。

这些测试对应"加固"与"可解释"两个目标：不是验证某个函数被调用，而是验证
**旧数据能升级、限制不会被静默截断、排除原因可复现、同一查询结果稳定**。
"""

from __future__ import annotations

import sqlite3
from datetime import timedelta

import pytest

from app.domain.models import now_local
from app.memory.contracts import MemoryContext, MemoryQuery
from app.memory.ranking import DEFAULT_RANKER, Ranker, RankingWeights
from app.memory.retrieval import retrieve
from app.memory.scope import owner_scope
from app.memory.types.semantic import SemanticPreferenceMemory
from app.memory.vector import VectorCache
from app.storage.db import SCHEMA_VERSION, Database, Repository


def save(memory, *, key="interest", value="博物馆", **kwargs):
    return memory.save_direct(key=key, value=value, source_text="用户明确保存", trip_id=None, **kwargs)


# ---------------------------------------------------------------- 3.1 迁移


def test_legacy_table_missing_all_new_columns_still_opens(tmp_path):
    """最古老的记忆表（只有初版列）必须能升级并读出记录。

    旧实现的迁移清单漏了 source_text / confirmed_at：真实旧库打开后读一条记忆就抛
    IndexError，而当时的"旧库测试"恰好建了这两列，把缺口掩住了。这里刻意只建初版列。
    """
    path = tmp_path / "legacy.db"
    with sqlite3.connect(path) as conn:
        conn.execute(
            """CREATE TABLE memories (
            id TEXT PRIMARY KEY, key TEXT NOT NULL, value TEXT NOT NULL,
            status TEXT NOT NULL, trip_id TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"""
        )
        conn.execute(
            "INSERT INTO memories VALUES (?,?,?,?,?,?,?)",
            ("mem_legacy", "pace", "轻松节奏", "confirmed", None,
             "2026-01-01T00:00:00", "2026-01-01T00:00:00"),
        )
    repo = Repository(Database(path))
    record = repo.get_memory("mem_legacy")
    assert record is not None and record.value == "轻松节奏"
    # 迁移补齐的列使用显式默认值：来源标 legacy，不猜测当时是否明确授权。
    assert record.source_kind == "legacy"
    assert record.source_text == ""
    assert record.version == 1 and record.scope.value == "global"
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_reopening_database_is_idempotent(tmp_path):
    """重复启动不应重复 ALTER、也不应重置版本号。"""
    path = tmp_path / "again.db"
    for _ in range(3):
        Database(path)
    with sqlite3.connect(path) as conn:
        columns = [row[1] for row in conn.execute("PRAGMA table_info(memories)")]
    assert columns.count("source_text") == 1
    assert len(columns) == len(set(columns))


# ---------------------------------------------------------------- 3.1 上限与诊断


def test_legacy_constraint_cap_cannot_drop_applicable_constraints(repo):
    """旧数量参数即使更小也不能省略硬限制。"""
    from app.memory.manager import MemoryService

    memory = MemoryService(repo)
    for index in range(9):
        save(memory, key=f"rule_{index}", value=f"限制{index}", strength="constraint")
    query = MemoryQuery(task="planner", max_constraints=5)
    result = memory.search(query)
    assert len(result.constraints) == 9
    assert result.constraints_omitted == 0
    assert result.diagnostics.excluded["constraint_cap"] == 0
    # 同分时按属性名/正文/ID 稳定排序（不用随机 id 作第一判据）：两次调用顺序一致。
    assert [hit.key for hit in result.constraints] == sorted(hit.key for hit in result.constraints)
    assert [hit.memory_id for hit in memory.search(query).constraints] == [
        hit.memory_id for hit in result.constraints
    ]


def test_diagnostics_explain_exclusions_without_leaking_text(repo):
    """诊断要能回答"这条为什么没被召回"，且样本只带 id/key，不带偏好正文。"""
    memory = SemanticPreferenceMemory(repo)
    other_subject = save(memory, key="interest", value="同行者偏好", subject="companion")
    other_place = save(memory, key="interest", value="别的城市", scope="destination", scope_value="西安")
    irrelevant = save(memory, key="custom_food", value="清淡饮食")
    pending = memory.propose(key="interest", value="未确认", source_text="", trip_id=None)

    records = repo.list_memories("confirmed") + [pending]
    query = MemoryQuery(
        task="planner",
        text="天文台",
        context=MemoryContext(destination_city="杭州", subjects=["self"]),
    )
    # 直接调用检索函数：它接收"已按 owner 取出"的记录，便于覆盖状态分支。
    result = retrieve(records, query, ranker=Ranker(vector_enabled=False), vectors=None)

    assert result.diagnostics.considered == len(records)
    assert result.diagnostics.excluded["status"] == 1  # pending
    assert result.diagnostics.excluded["subject"] == 1  # companion
    assert result.diagnostics.excluded["scope"] == 1  # 西安
    assert result.diagnostics.excluded["irrelevant"] == 1  # 与"天文台"无关
    assert result.preferences == []
    assert all(sample.memory_id and sample.key for sample in result.diagnostics.excluded_samples)
    assert other_subject.id not in {hit.memory_id for hit in result.preferences}
    assert other_place.id not in {hit.memory_id for hit in result.preferences}
    assert irrelevant.id not in {hit.memory_id for hit in result.preferences}


def test_expired_records_are_counted_by_reason(repo, monkeypatch):
    """过期判断在检索层做（而不是 SQL），因为它要进诊断计数。"""
    memory = SemanticPreferenceMemory(repo)
    deadline = now_local() + timedelta(hours=1)
    expired = save(memory, key="pace", value="轻松节奏", strength="constraint", expires_at=deadline)
    monkeypatch.setattr("app.memory.retrieval.now_local", lambda: deadline)
    records = repo.list_memories("confirmed")
    result = retrieve(records, MemoryQuery(task="planner"), ranker=Ranker(vector_enabled=False))
    assert result.diagnostics.excluded["expired"] == 1
    assert expired.id not in {hit.memory_id for hit in result.constraints}


def test_same_query_twice_produces_identical_result(repo):
    """确定性：同一查询两次调用必须逐字段相同（排序、分数、理由、诊断都不能抖）。"""
    memory = SemanticPreferenceMemory(repo)
    save(memory, key="pace", value="轻松节奏")
    save(memory, key="interest", value="博物馆")
    save(memory, key="transport", value="少换乘", strength="constraint")
    query = MemoryQuery(task="planner", text="想轻松一点，多看博物馆")
    first = retrieve(repo.list_memories("confirmed"), query)
    second = retrieve(repo.list_memories("confirmed"), query)
    assert first.model_dump() == second.model_dump()


# ---------------------------------------------------------------- 3.1 工作区


def test_search_api_exposes_cap_and_diagnostics(service):
    """调试接口与工作流走同一链路；旧参数不能让任何适用硬限制消失。"""
    from app.api.schemas import MemorySearchRequest
    from app.domain.models import Trip

    trip = service.repo.create_trip(Trip())
    for index in range(4):
        service.memory.save_direct(
            key=f"rule_{index}", value=f"限制{index}", strength="constraint",
            source_text="用户明确保存", trip_id=None,
        )
    payload = service.search_memories(
        MemorySearchRequest(trip_id=trip.id, task="planner", query="", max_constraints=2)
    )
    assert len(payload["constraints"]) == 4
    assert payload["constraints_omitted"] == 0
    assert payload["diagnostics"]["considered"] == 4
    assert payload["diagnostics"]["excluded"]["constraint_cap"] == 0
    assert payload["diagnostics"]["weights"]["structured"] == 1.0


def test_owner_scope_isolates_spaces_without_constructor_argument(repo):
    """owner 从请求上下文解析：同一个服务实例在不同工作区看到不同记忆。"""
    from app.memory.manager import MemoryService

    first, second = MemoryService(repo), MemoryService(repo)
    with owner_scope("team_alpha"):
        save(first, value="甲团队的偏好")
    with owner_scope("team_beta"):
        save(second, value="乙团队的偏好")
        assert {hit.value for hit in second.search(MemoryQuery(task="planner")).preferences} == {"乙团队的偏好"}
    with owner_scope("team_alpha"):
        assert {hit.value for hit in first.search(MemoryQuery(task="planner")).preferences} == {"甲团队的偏好"}
    # 默认工作区（无请求上下文）看不到其他工作区的记录。
    assert first.search(MemoryQuery(task="planner")).preferences == []


def test_explicit_owner_still_wins_over_request_scope(repo):
    """显式构造参数（服务端指定）优先，避免被请求头悄悄改写。"""
    from app.memory.manager import MemoryService

    bound = MemoryService(repo, owner_id="fixed_owner")
    with owner_scope("someone_else"):
        save(bound, value="固定工作区")
        assert bound.owner_id == "fixed_owner"
        assert MemoryService(repo).search(MemoryQuery(task="planner")).preferences == []


# ---------------------------------------------------------------- 3.2 别名与排序


def test_alias_table_normalizes_without_guessing_negation():
    """同义词归一：肯定式可包含匹配，否定式只做精确匹配，绝不把"不坐飞机"归一到飞机。"""
    from app.memory.aliases import canonical_value

    assert canonical_value("pace", "轻松节奏") == "relaxed"
    assert canonical_value("pace", "想轻松一点") == "relaxed"
    assert canonical_value("transport", "不坐飞机") == "train"
    assert canonical_value("transport", "飞机") == "flight"
    assert canonical_value("hotel_area", "西湖边") == "西湖边"  # 未知值原样保留


def test_synonym_phrase_recalls_record_stored_with_canonical_value(repo):
    """记录写 relaxed、用户说"轻松"，必须命中并且理由可解释。"""
    from app.memory.manager import MemoryService

    memory = MemoryService(repo)
    record = save(memory, key="pace", value="relaxed")
    result = memory.search(MemoryQuery(task="planner", text="这次想轻松一点"))
    assert [hit.memory_id for hit in result.preferences] == [record.id]
    assert any("BM25" in reason for reason in result.preferences[0].reasons)


def test_weights_are_explicit_and_ordering_is_stable():
    """排序权重是显式对象：结构化命中权重高于关键词，向量只做加分。"""
    ranker = Ranker(weights=RankingWeights(structured=1.0, keyword=0.6, vector=0.4))
    assert ranker.score(structured=True, keyword=0.0, vector=0.0) > ranker.score(
        structured=False, keyword=5.0, vector=0.0
    )
    assert ranker.score(structured=False, keyword=0.0, vector=0.0) == 0.0
    assert DEFAULT_RANKER.weights.as_dict().keys() == {"structured", "keyword", "vector"}


# ---------------------------------------------------------------- 3.5 向量与降级


def test_vector_channel_reports_status_and_survives_embedding_failure(repo, monkeypatch):
    """向量通道必须可观测、可降级：失败时回落到 BM25，结果仍可解释。"""
    memory = SemanticPreferenceMemory(repo)
    save(memory, key="interest", value="博物馆")

    healthy = VectorCache(dim=64)
    ok = retrieve(repo.list_memories("confirmed"), MemoryQuery(text="博物馆"),
                  ranker=Ranker(vector_dim=64), vectors=healthy)
    assert ok.diagnostics.vector_status == "ok"

    def broken(self, text):  # noqa: ANN001 - 模拟外部嵌入实现不可用
        raise RuntimeError("embedding service down")

    monkeypatch.setattr(VectorCache, "embed", broken)
    degraded = retrieve(repo.list_memories("confirmed"), MemoryQuery(text="博物馆"),
                        ranker=Ranker(vector_dim=64), vectors=healthy)
    assert degraded.diagnostics.vector_status == "unavailable"
    assert [hit.value for hit in degraded.preferences] == ["博物馆"]  # 词面通道仍然工作

    disabled = retrieve(repo.list_memories("confirmed"), MemoryQuery(text="博物馆"),
                        ranker=Ranker(vector_enabled=False), vectors=None)
    assert disabled.diagnostics.vector_status == "disabled"


def test_vector_cache_is_versioned_and_never_resurrects_deleted_records(repo):
    """索引只是缓存：编辑后换版本、删除后不可召回。"""
    from app.memory.manager import MemoryService

    memory = MemoryService(repo)
    record = save(memory, value="博物馆")
    memory.search(MemoryQuery(task="planner", text="博物馆"))
    assert len(memory.vectors) >= 1

    revised = memory.update(record.id, expected_version=record.version, value="自然景观")
    memory.search(MemoryQuery(task="planner", text="自然景观"))
    # 旧版本的向量被主动清理，新版本重新计算：缓存条数不随编辑增长。
    assert len(memory.vectors) == 1
    assert revised.version == record.version + 1

    assert memory.delete(record.id)
    memory.search(MemoryQuery(task="planner", text="自然景观"))
    assert len(memory.vectors) == 0
    assert memory.search(MemoryQuery(task="planner", text="自然景观")).preferences == []


def test_vector_cache_hit_avoids_reembedding(repo):
    """同一版本重复检索不再调用嵌入实现（缓存命中），这是 P95 目标的前提。"""
    calls: list[str] = []
    from app.memory.vector import HashingEmbedder

    original = HashingEmbedder.embed

    def counting(self, text):  # noqa: ANN001 - 统计调用次数
        calls.append(text)
        return original(self, text)

    HashingEmbedder.embed = counting
    try:
        from app.memory.manager import MemoryService

        memory = MemoryService(repo)
        save(memory, value="博物馆")
        memory.search(MemoryQuery(task="planner", text="博物馆"))
        first_round = len(calls)
        memory.search(MemoryQuery(task="planner", text="博物馆"))
        # 第二轮只多一次查询编码，记录向量命中缓存。
        assert len(calls) == first_round + 1
    finally:
        HashingEmbedder.embed = original
