"""私人资料生命周期：校验归属、原子保存版本、精确切块并持久化索引意图。"""

from __future__ import annotations

from hashlib import sha256
import json

from app.auth import Actor
from app.domain.models import new_id
from app.errors import InputError
from app.retrieval.chunking import chunk_document, normalize_content
from app.retrieval.contracts import PrivateDocumentInput, PrivateDocumentUpdate
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.schema import enqueue_index, insert_chunks, utc_now


class DocumentService:
    """普通调用只有私人创建和编辑入口，不接受 visibility、owner 或发布权限。"""

    def __init__(self, repository: KnowledgeRepository) -> None:
        """绑定存储；Actor 由每次调用明确传入，不能缓存启动时的用户身份。"""
        self.repo = repository

    @staticmethod
    def _content(request: PrivateDocumentInput) -> str:
        """规范化后的正文才是引用基准，空白文档拒绝入库。"""
        content = normalize_content(request.content)
        if not content:
            raise InputError("文档内容为空")
        return content

    @staticmethod
    def _save_version(conn, document_id: str, owner_id: str, version: int, request: PrivateDocumentInput, content: str) -> None:
        """正文、元数据快照、片段和索引任务共享事务，不会留下半份资料。"""
        metadata = request.model_dump(include={"title", "kind", "source_kind", "source_url", "city"})
        conn.execute(
            """INSERT INTO kb_document_versions
            (document_id,version,content,content_hash,metadata_json,published_at,publication_status,index_status)
            VALUES (?,?,?,?,?,?,'private','pending')""",
            (document_id, version, content, sha256(content.encode()).hexdigest(), json.dumps(metadata, ensure_ascii=False),
             request.published_at.isoformat() if request.published_at else None),
        )
        insert_chunks(conn, chunk_document(document_id, version, content))
        enqueue_index(conn, document_id, owner_id, version)

    def create_private(self, actor: Actor, request: PrivateDocumentInput):
        """创建个人通用或旅行私人资料；ID 与所有者由服务端确定。"""
        content = self._content(request)
        document_id, now = new_id("doc"), utc_now()
        with self.repo.transaction() as conn:
            self.repo.require_trip(conn, actor, request.trip_id)
            conn.execute(
                """INSERT INTO kb_documents
                (id,visibility,owner_id,trip_id,title,kind,source_kind,source_url,city,active_version,status,created_at,updated_at)
                VALUES (?,'private',?,?,?,?,?,?,?,1,'active',?,?)""",
                (document_id, actor.user_id, request.trip_id, request.title, request.kind, request.source_kind,
                 request.source_url, request.city, now, now),
            )
            self._save_version(conn, document_id, actor.user_id, 1, request, content)
        return self.repo.get(actor, document_id, 1)

    def update_private(self, actor: Actor, document_id: str, request: PrivateDocumentUpdate):
        """CAS 更新：保留历史快照，原子切换当前版本，旧任务与旧向量立即失效。"""
        content = self._content(request)
        with self.repo.transaction() as conn:
            old = self.repo.require_private(conn, actor, document_id, request.expected_version)
            if old["trip_id"] != request.trip_id:
                raise InputError("资料归属范围不能通过编辑转移，请在目标范围另建资料")
            version = request.expected_version + 1
            self._save_version(conn, document_id, actor.user_id, version, request, content)
            conn.execute(
                """UPDATE kb_documents SET title=?,kind=?,source_kind=?,source_url=?,city=?,active_version=?,updated_at=?
                WHERE id=? AND owner_id=? AND active_version=?""",
                (request.title, request.kind, request.source_kind, request.source_url, request.city, version, utc_now(),
                 document_id, actor.user_id, request.expected_version),
            )
            conn.execute(
                "UPDATE kb_document_versions SET index_status='superseded' WHERE document_id=? AND version<?",
                (document_id, version),
            )
            conn.execute(
                """UPDATE kb_jobs SET status='cancelled',lease_token=NULL,lease_until=NULL
                WHERE target_id=? AND expected_version<? AND status IN ('pending','running')""", (document_id, version)
            )
        return self.repo.get(actor, document_id, version)

    def delete_private(self, actor: Actor, document_id: str, expected_version: int) -> None:
        """删除所有正文版本及派生索引；任务留无正文的取消标记，旧写回无法复活资料。"""
        with self.repo.transaction() as conn:
            self.repo.require_private(conn, actor, document_id, expected_version)
            conn.execute(
                "UPDATE kb_jobs SET status='cancelled',lease_token=NULL,lease_until=NULL WHERE target_id=?", (document_id,)
            )
            # FK 级联删除全部版本、片段与向量。旧迁移表也清理，避免退役表保留第二份正文。
            conn.execute("DELETE FROM kb_documents WHERE id=?", (document_id,))
            conn.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
            conn.execute("DELETE FROM documents WHERE id=?", (document_id,))
            # 历史行程保留。可定位的证据正文立即移除，其他检查点快照在使用前再次验证引用。
            doc_expr = "payload_json::jsonb#>>'{payload,document_id}'" if self.repo.db.dialect == "postgres" else "json_extract(payload_json,'$.payload.document_id')"
            rows = conn.execute(f"SELECT id,payload_json FROM evidence WHERE {doc_expr}=?", (document_id,)).fetchall()
            for row in rows:
                evidence = json.loads(row["payload_json"])
                evidence.update(summary="来源资料已删除", citation="来源已删除或不可用", status="unknown")
                evidence["payload"] = {"document_id": document_id, "source_unavailable": True}
                conn.execute("UPDATE evidence SET payload_json=? WHERE id=?", (json.dumps(evidence, ensure_ascii=False), row["id"]))
