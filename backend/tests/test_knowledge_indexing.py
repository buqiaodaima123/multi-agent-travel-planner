"""索引执行的生产边界：持久化、空间隔离、租约、并发删除和有限重试。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest

from app.auth import Actor
from app.retrieval.contracts import PrivateDocumentInput, PrivateDocumentUpdate
from app.retrieval.embeddings import EmbeddingSpec, EmbeddingUnavailableError
from app.retrieval.indexing import IndexWorker
from app.retrieval.ingestion import DocumentService
from app.retrieval.jobs import IndexQueue
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.vector_codec import fingerprint, unpack_vector

ACTOR = Actor("local_user")


class ControlledEncoder:
    """固定方向模拟不同语义，不模拟网络效果；实网质量由单独验收脚本测量。"""

    def __init__(self, spec=None):
        """允许替换同维不同空间，以检查索引身份不只依赖维度。"""
        self._spec = spec or EmbeddingSpec("controlled", 4, "v1", "test")
        self.encoded = []
        self.query_calls = 0
        self.error = None
        self.on_encode = None
        self.on_query = None

    @property
    def spec(self):
        """测试专用空间与真实提供方保持同一契约。"""
        return self._spec

    def direction(self, text):
        """中英文词映射到明确方向，确保语义独有召回不借助关键词重叠。"""
        index = 0 if any(t in text.lower() for t in ("轮椅", "坡道", "mobility", "平缓")) else (
            1 if any(t in text.lower() for t in ("预约", "booking", "登记")) else 2 if "噪声" in text else 3)
        return tuple(float(i == index) for i in range(self.spec.dimension))

    def embed(self, text):
        """同步编码入口供契约要求的最小提供方使用。"""
        return self.embed_many([text])[0]

    def embed_many(self, texts):
        """在编码完成前触发一次并发事件，模拟用户编辑或删除正在处理的资料。"""
        self.encoded.extend(texts)
        if self.error:
            raise EmbeddingUnavailableError(self.error)
        if self.on_encode:
            callback, self.on_encode = self.on_encode, None
            callback()
        return [self.direction(text) for text in texts]

    def embed_query(self, text):
        """查询计数可证明检索没有偷偷为正文补编码。"""
        self.query_calls += 1
        if self.error:
            raise EmbeddingUnavailableError(self.error)
        if self.on_query:
            callback, self.on_query = self.on_query, None
            callback()
        return self.direction(text)


@pytest.fixture
def kb(repo):
    """每例使用隔离库，不读写用户资料。"""
    return KnowledgeRepository(repo.db)


def create(kb, text="轮椅可使用平缓坡道"):
    """创建单片段资料，便于精确断言实际编码次数和版本。"""
    return DocumentService(kb).create_private(ACTOR, PrivateDocumentInput(title="通行说明", content=text))


def test_vectors_survive_restart_and_unchanged_revision_reuses_encoding(kb, settings):
    """重启不重编码；相同正文和元数据的新版本复用持久化向量。"""
    encoder = ControlledEncoder()
    doc = create(kb)
    first = IndexWorker(kb, settings, embedder=encoder).step()
    assert first.status == "succeeded" and first.encoded_chunks == 1
    assert IndexWorker(KnowledgeRepository(kb.db), settings, embedder=encoder).step() is None
    DocumentService(kb).update_private(ACTOR, doc.id, PrivateDocumentUpdate(title=doc.title, content=doc.content, expected_version=1))
    reused = IndexWorker(kb, settings, embedder=encoder).step()
    assert reused.reused_chunks == 1 and reused.encoded_chunks == 0
    assert len(encoder.encoded) == 1
    with kb.db.connect() as conn:
        rows = conn.execute("SELECT dimension,vector_blob FROM kb_vectors").fetchall()
        assert len(rows) == 2
        assert all(unpack_vector(row["vector_blob"], row["dimension"]) == (1, 0, 0, 0) for row in rows)


@pytest.mark.parametrize("change", [{"model_id": "different"}, {"dimension": 8}, {"index_version": "v2"}, {"provider_id": "different"}])
def test_every_space_component_forces_separate_index(kb, settings, change):
    """相同维度的不同模型也不能共享向量，改变维度等其他部分同样需要新任务。"""
    first = ControlledEncoder()
    create(kb)
    IndexWorker(kb, settings, embedder=first).step()
    second = ControlledEncoder(replace(first.spec, **change))
    outcome = IndexWorker(kb, settings, embedder=second).step()
    assert outcome.status == "succeeded" and outcome.encoded_chunks == 1
    assert fingerprint(first.spec) != fingerprint(second.spec)
    with kb.db.connect() as conn:
        assert conn.execute("SELECT COUNT(DISTINCT embedding_fingerprint) FROM kb_vectors").fetchone()[0] == 2


def test_title_change_does_not_reuse_old_encoding(kb, settings):
    """标题是编码输入的一部分，正文未变也必须重新计算改变语义的标题。"""
    encoder = ControlledEncoder()
    doc = create(kb)
    worker = IndexWorker(kb, settings, embedder=encoder)
    worker.step()
    DocumentService(kb).update_private(ACTOR, doc.id, PrivateDocumentUpdate(title="新标题", content=doc.content, expected_version=1))
    assert worker.step().encoded_chunks == 1


@pytest.mark.parametrize("event", ["delete", "update"])
def test_changed_document_during_encoding_cannot_be_written_back(kb, settings, event):
    """网络调用期间没有写锁；用户修改成功后旧编码结果必须整批丢弃。"""
    encoder = ControlledEncoder()
    doc = create(kb)
    service = DocumentService(kb)
    encoder.on_encode = (lambda: service.delete_private(ACTOR, doc.id, 1)) if event == "delete" else (
        lambda: service.update_private(ACTOR, doc.id, PrivateDocumentUpdate(title="新正文", content="预约登记", expected_version=1)))
    result = IndexWorker(kb, settings, embedder=encoder).step()
    assert result.status == "lease_lost"
    with kb.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM kb_vectors").fetchone()[0] == 0
    if event == "update":
        assert IndexWorker(kb, settings, embedder=encoder).step().status == "succeeded"


def test_two_workers_cannot_claim_same_live_lease(kb, settings):
    """领取事务串行化，同一个就绪任务最多交给一个执行者。"""
    create(kb)
    queue = IndexQueue(kb, settings)
    space = fingerprint(ControlledEncoder().spec)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: queue.claim(space), range(2)))
    assert sum(result is not None for result in results) == 1


def test_expired_lease_recovers_with_new_token_and_exhausts_attempts(kb, settings):
    """崩溃后的租约可恢复，旧令牌失效；反复崩溃也受总尝试次数限制。"""
    doc = create(kb)
    now = [datetime.now(timezone.utc) + timedelta(seconds=1)]
    queue = IndexQueue(kb, settings, clock=lambda: now[0])
    space = fingerprint(ControlledEncoder().spec)
    previous = queue.claim(space)
    for expected_attempts in (2, 3):
        now[0] += timedelta(seconds=settings.kb_lease_seconds + 1)
        current = queue.claim(space)
        assert current.attempts == expected_attempts and current.token != previous.token
        with kb.transaction() as conn:
            assert not kb.index_write_allowed(conn, previous.id, previous.token, now[0].isoformat())
        previous = current
    now[0] += timedelta(seconds=settings.kb_lease_seconds + 1)
    assert queue.claim(space) is None
    assert kb.get(ACTOR, doc.id).index_status == "failed"


@pytest.mark.parametrize("code,retries", [("embedding_auth_failed", False), ("embedding_input_invalid", False),
                                          ("embedding_service_error", True), ("embedding_timeout", True), ("embedding_rate_limited", True)])
def test_only_transient_failures_retry_and_limit_is_persistent(kb, settings, code, retries):
    """失败分类决定重试，进程重建也不能重置 attempts 逃过预算。"""
    encoder = ControlledEncoder()
    encoder.error = code
    doc = create(kb)
    now = [datetime.now(timezone.utc) + timedelta(seconds=1)]
    count = 3 if retries else 1
    for attempt in range(count):
        worker = IndexWorker(kb, settings, embedder=encoder, clock=lambda: now[0])
        result = worker.step()
        assert result.status == ("pending" if retries and attempt < 2 else "failed")
        now[0] += timedelta(minutes=10)
    assert worker.step() is None
    assert kb.jobs(ACTOR, doc.id)[0]["attempts"] == count


def test_invalid_vector_contract_is_permanent_failure(kb, settings):
    """返回数量正确而维度不对时，也不能补零或无限重试。"""
    encoder = ControlledEncoder()
    encoder.embed_many = lambda texts: [(1.0,)] * len(texts)
    doc = create(kb)
    outcome = IndexWorker(kb, settings, embedder=encoder).step()
    assert outcome.status == "failed" and outcome.error_code == "embedding_contract_invalid"
    assert kb.jobs(ACTOR, doc.id)[0]["attempts"] == 1


def test_worker_cli_indexes_once_and_reuses_persistent_state_on_second_process(kb):
    """真实启动两个独立进程，验证命令入口和跨进程持久化；强制离线且绑定合成库。"""
    doc = create(kb)
    root = Path(__file__).resolve().parents[2]
    environment = dict(os.environ, TRAVEL_DATABASE_PATH=str(kb.db.path), TRAVEL_OFFLINE_DEMO="1", TRAVEL_EMBEDDING_PROVIDER="hashing")
    for expected_encoded in ("新编码 1", None):
        completed = subprocess.run([sys.executable, str(root / "backend/scripts/knowledge_worker.py"), "--once"],
                                   cwd=root, env=environment, capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert completed.returncode == 0
        if expected_encoded:
            assert expected_encoded in completed.stdout
        else:
            assert "新编码" not in completed.stdout
    assert kb.get(ACTOR, doc.id).index_status == "ready"
