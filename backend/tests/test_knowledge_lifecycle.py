"""知识库 A＋B 的权限、原子版本、引用、迁移与旧任务写回回归。"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import sqlite3

import pytest

from app.auth import Actor, actor_scope
from app.domain.models import Trip
from app.errors import ConflictError, InputError, NotFoundError
from app.retrieval.chunking import chunk_document, normalize_content
from app.retrieval.contracts import PrivateDocumentInput, PrivateDocumentUpdate
from app.retrieval.ingestion import DocumentService
from app.retrieval.repository import KnowledgeRepository
from app.storage.db import Database, Repository, SCHEMA, SCHEMA_VERSION

A = Actor("alice")
B = Actor("bob")


@pytest.fixture
def documents(repo):
    """复用隔离测试数据库，任何测试都不读取本机业务资料。"""
    return DocumentService(KnowledgeRepository(repo.db))


def make_trip(repo, actor=A):
    """内部构造身份仍须显式绑定上下文，模拟真实请求的服务端身份传播。"""
    with actor_scope(actor):
        return repo.create_trip(Trip())


def test_general_and_trip_documents_have_one_authoritative_store(repo, documents, store):
    """通用资料跨自己的旅行复用，旅行资料不跨范围；旧入口读到相同的正文。"""
    first, second = make_trip(repo), make_trip(repo)
    general = documents.create_private(A, PrivateDocumentInput(title="通用", content="成都预约规则"))
    private = documents.create_private(A, PrivateDocumentInput(title="行程", content="成都预约规则", trip_id=first.id))
    with actor_scope(A):
        assert {c.document_id for c in store.retrieve(first.id, "预约")} == {general.id, private.id}
        assert {c.document_id for c in store.retrieve(second.id, "预约")} == {general.id}
        assert repo.get_document(private.id).content == private.content
        assert repo.list_documents(first.id)[0].id == private.id
        with repo.db.connect() as conn:
            assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 0


def test_foreign_actor_cannot_read_write_or_attach_trip(repo, documents):
    """已知 ID、管理员标志都不能授予私人正文访问权。"""
    trip = make_trip(repo)
    doc = documents.create_private(A, PrivateDocumentInput(title="私人", content="秘密", trip_id=trip.id))
    for actor in (B, Actor("bob", is_admin=True)):
        assert documents.repo.list(actor) == []
        for action in (
            lambda: documents.repo.get(actor, doc.id),
            lambda: documents.repo.get(actor, doc.id, 1),
            lambda: documents.repo.jobs(actor, doc.id),
            lambda: documents.repo.list(actor, trip_id=trip.id),
            lambda: documents.create_private(actor, PrivateDocumentInput(title="冒用", content="正文", trip_id=trip.id)),
            lambda: documents.update_private(actor, doc.id, PrivateDocumentUpdate(title="更改", content="泄漏", expected_version=1)),
            lambda: documents.delete_private(actor, doc.id, 1),
        ):
            with pytest.raises(NotFoundError):
                action()
    assert documents.repo.get(A, doc.id).content == "秘密"


@pytest.mark.parametrize("text", [
    "  # 成都\r\n\r\n段落一。\r\n\r\n## 预约\r\n提前预约。  ",
    "第一段。" * 250 + "\n\n# 第二章\n" + "正文。" * 200,
    "第一页内容。\f\f第二页以后的内容。",
    "很长的连续文本" * 500,
])
def test_chunks_exactly_locate_normalized_source(text):
    """长文、空白、标题与分页符均必须逐字定位，且覆盖全部非空白字符。"""
    content = normalize_content(text)
    chunks = chunk_document("doc_test", 2, content)
    covered = set()
    for chunk in chunks:
        assert content[chunk.char_start:chunk.char_end] == chunk.text
        assert chunk.text and len(chunk.text) <= 600
        assert chunk.document_version == 2 and "_v2_" in chunk.id
        covered.update(range(chunk.char_start, chunk.char_end))
    assert all(i in covered for i, char in enumerate(content) if not char.isspace())
    if "## 预约" in content:
        assert any("成都" in c.heading_path for c in chunks)


def test_edit_switches_current_version_preserves_history_and_invalidates_references(repo, documents, store):
    """更新不是原位覆盖；旧正文可显式查看，但不再进入检索或模型证据。"""
    trip = make_trip(repo)
    doc = documents.create_private(A, PrivateDocumentInput(title="旧标题", content="旧路线 legacyrouteonly", trip_id=trip.id))
    with actor_scope(A):
        evidence = store.evidence_for_chunks(trip.id, store.retrieve(trip.id, "legacyrouteonly"))[0]
        repo.save_evidence([evidence])
    changed = documents.update_private(A, doc.id, PrivateDocumentUpdate(
        title="新标题", content="新路线金星", trip_id=trip.id, expected_version=1,
    ))
    assert changed.version == changed.active_version == 2
    assert documents.repo.get(A, doc.id, 1).title == "旧标题"
    assert documents.repo.get(A, doc.id, 1).content == "旧路线 legacyrouteonly"
    assert not documents.repo.reference_available(A, doc.id, 1)
    assert documents.repo.reference_available(A, doc.id, 2, changed.chunks[0].id)
    assert {job["status"] for job in documents.repo.jobs(A, doc.id)} == {"pending", "cancelled"}
    with actor_scope(A):
        assert not store.retrieve(trip.id, "legacyrouteonly")
        assert store.retrieve(trip.id, "金星")[0].document_version == 2
        assert repo.get_evidence(evidence.id).payload["source_unavailable"]
        assert "legacyrouteonly" not in repo.get_evidence(evidence.id).model_dump_json()


def test_concurrent_edit_has_exactly_one_winner(documents):
    """两个请求基于同一个版本提交，写锁内的版本检查只允许一个生效。"""
    doc = documents.create_private(A, PrivateDocumentInput(title="原文", content="正文"))
    def edit(number):
        """线程显式传入可信 Actor，不依赖线程池继承请求上下文。"""
        try:
            documents.update_private(A, doc.id, PrivateDocumentUpdate(title=f"版本{number}", content="新正文", expected_version=1))
            return "saved"
        except ConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sorted(pool.map(edit, (1, 2))) == ["conflict", "saved"]
    assert documents.repo.get(A, doc.id).active_version == 2


def test_scope_cannot_be_changed_by_edit(repo, documents):
    """更新正文不能顺带将旅行私人资料改成跨旅行资料。"""
    trip = make_trip(repo)
    doc = documents.create_private(A, PrivateDocumentInput(title="旅行", content="正文", trip_id=trip.id))
    with pytest.raises(InputError):
        documents.update_private(A, doc.id, PrivateDocumentUpdate(title="通用", content="正文", expected_version=1))
    assert documents.repo.get(A, doc.id).active_version == 1


def test_partial_failure_rolls_back_document_chunks_and_job(documents, monkeypatch):
    """片段写入失败时不能留下文档壳、孤立版本或待处理任务。"""
    def fail(*args):
        """模拟落库故障，验证事务而不是镜像正常实现。"""
        raise RuntimeError("模拟片段写入失败")
    monkeypatch.setattr("app.retrieval.ingestion.insert_chunks", fail)
    with pytest.raises(RuntimeError):
        documents.create_private(A, PrivateDocumentInput(title="失败", content="正文"))
    with documents.repo.db.connect() as conn:
        for table in ("kb_documents", "kb_document_versions", "kb_chunks", "kb_jobs"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0


def test_delete_removes_all_versions_vectors_and_blocks_running_job(documents):
    """模拟索引已领取后用户删除；旧任务租约仍在也不能把正文写回来。"""
    doc = documents.create_private(A, PrivateDocumentInput(title="待索引", content="删除正文"))
    job = documents.repo.jobs(A, doc.id)[0]
    now = datetime.now(timezone.utc)
    with documents.repo.transaction() as conn:
        conn.execute("UPDATE kb_jobs SET status='running',lease_token='lease',lease_until=? WHERE id=?",
                     ((now + timedelta(minutes=5)).isoformat(), job["id"]))
        conn.execute("INSERT INTO kb_vectors VALUES (?,?,?, ?,?)", (doc.chunks[0].id, "synthetic", 1, b"test", now.isoformat()))
        assert documents.repo.index_write_allowed(conn, job["id"], "lease", now.isoformat())
        assert not documents.repo.index_write_allowed(conn, job["id"], "wrong", now.isoformat())
        assert not documents.repo.index_write_allowed(conn, job["id"], "lease", (now + timedelta(minutes=6)).isoformat())
    documents.delete_private(A, doc.id, 1)
    with documents.repo.transaction() as conn:
        assert not documents.repo.index_write_allowed(conn, job["id"], "lease", now.isoformat())
        for table in ("kb_documents", "kb_document_versions", "kb_chunks", "kb_vectors"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
        assert conn.execute("SELECT status FROM kb_jobs WHERE id=?", (job["id"],)).fetchone()[0] == "cancelled"


def test_stale_delete_cannot_remove_new_version(documents):
    """过期页面上的删除操作必须冲突，不能删除另一请求刚保存的内容。"""
    doc = documents.create_private(A, PrivateDocumentInput(title="版本", content="第一版"))
    documents.update_private(A, doc.id, PrivateDocumentUpdate(title="版本", content="第二版", expected_version=1))
    with pytest.raises(ConflictError):
        documents.delete_private(A, doc.id, 1)
    assert documents.repo.get(A, doc.id).content == "第二版"


def test_restart_preserves_pending_jobs_and_versions(repo, documents):
    """A＋B 的 pending 任务跨进程保存；本阶段不声称已执行索引。"""
    doc = documents.create_private(A, PrivateDocumentInput(title="持久化", content="正文"))
    reopened = KnowledgeRepository(Database(repo.db.path))
    assert reopened.get(A, doc.id).index_status == "pending"
    assert reopened.jobs(A, doc.id)[0]["status"] == "pending"


def test_deleted_document_cannot_reenter_workflow_from_checkpoint(repo, documents, store, workflow):
    """实际保存检查点后删除来源，再读取工作流不能回传旧正文。"""
    trip = make_trip(repo)
    doc = documents.create_private(A, PrivateDocumentInput(title="检查点资料", content="privatecheckpointsecret", trip_id=trip.id))
    with actor_scope(A):
        evidence = store.evidence_for_chunks(trip.id, store.retrieve(trip.id, "privatecheckpointsecret"))[0]
        repo.save_evidence([evidence])
        workflow.graph.update_state(workflow._config(trip.id), {"trip_id": trip.id, "evidence": [evidence.model_dump(mode="json")]})
        assert "privatecheckpointsecret" in json.dumps(workflow.get_state(trip.id))
        documents.delete_private(A, doc.id, 1)
        assert workflow.get_state(trip.id)["evidence"] == []
        assert "privatecheckpointsecret" not in repo.get_evidence(evidence.id).model_dump_json()


def make_legacy_db(path, *, invalid_chunk=False):
    """构造真正没有旅行 owner 列的旧库，不通过新服务预先修复测试数据。"""
    old_schema = SCHEMA.replace("    owner_id TEXT NOT NULL DEFAULT 'local_user',\n", "", 1)
    with sqlite3.connect(path) as conn:
        conn.executescript(old_schema)
        conn.execute("INSERT INTO trips(id,title,stage,requirements_json,created_at,updated_at) VALUES ('legacy_trip','旧旅行','collecting','{}',?,?)",
                     ("2026-01-01T00:00:00", "2026-01-01T00:00:00"))
        for document_id, trip_id in (("legacy_doc", "legacy_trip"), ("orphan_doc", "missing_trip")):
            conn.execute("INSERT INTO documents(id,trip_id,title,kind,source,content,created_at) VALUES (?,?,?,'guide','paste',?,?)",
                         (document_id, trip_id, "旧攻略", "  成都预约。  ", "2026-01-01T00:00:00"))
        conn.execute("INSERT INTO chunks VALUES ('legacy_chunk','legacy_doc','legacy_trip',0,?,0,9,NULL,?)",
                     ("找不到的正文" if invalid_chunk else "成都预约。", "2026-01-01T00:00:00"))
        conn.execute("PRAGMA user_version=2")


def test_legacy_migration_backups_preserves_ids_and_quarantines_orphans(tmp_path):
    """旧正文、ID 和引用保留，来源未知的孤立记录不能成为通用私人或公共资料。"""
    path = tmp_path / "legacy.sqlite"
    make_legacy_db(path)
    database = Database(path)
    kb = KnowledgeRepository(database)
    doc = kb.get(Actor("local_user"), "legacy_doc")
    assert doc.content == "  成都预约。  " and doc.owner_id == "local_user"
    assert doc.chunks[0].id == "legacy_chunk"
    assert doc.content[doc.chunks[0].char_start:doc.chunks[0].char_end] == "成都预约。"
    assert Repository(database).get_trip("legacy_trip").owner_id == "local_user"
    assert len(kb.list(Actor("local_user"))) == 1
    with pytest.raises(NotFoundError):
        kb.get(Actor("local_user"), "orphan_doc")
    backups = list(tmp_path.glob("*.bak"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert conn.execute("SELECT content FROM documents WHERE id='legacy_doc'").fetchone()[0] == doc.content
    Database(path)
    assert len(list(tmp_path.glob("*.bak"))) == 1
    assert len(kb.jobs(Actor("local_user"), doc.id)) == 1


def test_invalid_legacy_reference_rolls_back_entire_upgrade(tmp_path):
    """无法保留引用时升级失败，旧库仍可恢复，不把 user_version 提前抬高。"""
    path = tmp_path / "broken.sqlite"
    make_legacy_db(path, invalid_chunk=True)
    with pytest.raises(ValueError, match="迁移已回滚"):
        Database(path)
    with sqlite3.connect(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert "owner_id" not in [row[1] for row in conn.execute("PRAGMA table_info(trips)")]
        assert conn.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == 2
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='kb_documents'").fetchone()


def test_migrated_delete_removes_legacy_copy(tmp_path):
    """退役表不再参与读取，用户删除时仍要清理可定位的旧正文副本。"""
    path = tmp_path / "legacy.sqlite"
    make_legacy_db(path)
    database = Database(path)
    service = DocumentService(KnowledgeRepository(database))
    service.delete_private(Actor("local_user"), "legacy_doc", 1)
    Database(path)
    with database.connect() as conn:
        assert not conn.execute("SELECT 1 FROM documents WHERE id='legacy_doc'").fetchone()
        assert not conn.execute("SELECT 1 FROM chunks WHERE document_id='legacy_doc'").fetchone()
        assert not conn.execute("SELECT 1 FROM kb_documents WHERE id='legacy_doc'").fetchone()
