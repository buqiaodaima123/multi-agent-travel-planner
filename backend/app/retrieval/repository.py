"""知识库 SQL：权限过滤、版本快照和索引写回边界集中于此。"""

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from typing import Iterator, TYPE_CHECKING

from app.auth import Actor
from app.errors import AppError, ConflictError, NotFoundError
from app.retrieval.contracts import KnowledgeChunk, KnowledgeDocument, KnowledgeListItem

if TYPE_CHECKING:
    from app.storage.db import Database


class KnowledgeRepository:
    """仅接受服务端 Actor；SQL 的所有用户输入均使用参数绑定。"""

    def __init__(self, database: Database) -> None:
        """复用主数据库连接管理，不建立独立或内存中的私人缓存。"""
        self.db = database

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """先领取 SQLite 写锁再检查版本，阻止两个编辑同时覆盖同一版本。"""
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    @staticmethod
    def require_trip(conn: sqlite3.Connection, actor: Actor, trip_id: str | None) -> None:
        """私人旅行必须属于当前用户；管理员也不自动拥有他人的私人正文。"""
        if trip_id is not None and not conn.execute(
            "SELECT 1 FROM trips WHERE id=? AND owner_id=?", (trip_id, actor.user_id)
        ).fetchone():
            raise NotFoundError("旅行不存在或无权访问")

    @staticmethod
    def require_private(conn: sqlite3.Connection, actor: Actor, document_id: str, expected_version: int | None = None):
        """不存在与无权限统一为 404，避免暴露私人记录的存在性。"""
        row = conn.execute(
            "SELECT * FROM kb_documents WHERE id=? AND visibility='private' AND owner_id=? AND status='active'",
            (document_id, actor.user_id),
        ).fetchone()
        if not row:
            raise NotFoundError("资料不存在或无权访问")
        KnowledgeRepository.require_trip(conn, actor, row["trip_id"])
        if expected_version is not None and row["active_version"] != expected_version:
            raise ConflictError("资料版本已变化，请重新读取后再修改")
        return row

    @staticmethod
    def _readable(conn: sqlite3.Connection, actor: Actor, document_id: str):
        """公共资料未来也必须已发布；未发布候选不会混入普通正文接口。"""
        row = conn.execute(
            """SELECT d.* FROM kb_documents d JOIN kb_document_versions v
            ON v.document_id=d.id AND v.version=d.active_version
            WHERE d.id=? AND d.status='active' AND
            ((d.visibility='private' AND d.owner_id=?) OR
             (d.visibility='public' AND v.publication_status='published'))""",
            (document_id, actor.user_id),
        ).fetchone()
        if not row:
            raise NotFoundError("资料不存在或无权访问")
        KnowledgeRepository.require_trip(conn, actor, row["trip_id"])
        return row

    @staticmethod
    def _chunks(conn: sqlite3.Connection, document_id: str, version: int) -> list[KnowledgeChunk]:
        """调用方已经校验文档权限；按确定版本读取，绝不混合新旧字符位置。"""
        rows = conn.execute(
            "SELECT * FROM kb_chunks WHERE document_id=? AND document_version=? ORDER BY ordinal",
            (document_id, version),
        ).fetchall()
        return [KnowledgeChunk(**{**dict(row), "heading_path": json.loads(row["heading_path_json"])}) for row in rows]

    def get(self, actor: Actor, document_id: str, version: int | None = None) -> KnowledgeDocument:
        """全文阅读独立于检索；历史私人版本也重新校验当前所有者和旅行归属。"""
        with self.db.connect() as conn:
            d = self._readable(conn, actor, document_id)
            selected = d["active_version"] if version is None else version
            v = conn.execute(
                "SELECT * FROM kb_document_versions WHERE document_id=? AND version=?", (document_id, selected)
            ).fetchone()
            if not v or (d["visibility"] == "public" and v["publication_status"] != "published"):
                raise NotFoundError("资料版本不存在或未发布")
            metadata = json.loads(v["metadata_json"])
            return KnowledgeDocument(
                **{key: d[key] for key in ("id", "visibility", "owner_id", "trip_id", "active_version", "created_at", "updated_at")},
                **metadata, version=selected, content=v["content"], content_hash=v["content_hash"],
                published_at=v["published_at"], publication_status=v["publication_status"], index_status=v["index_status"],
                chunks=self._chunks(conn, document_id, selected),
            )

    def list(self, actor: Actor, *, trip_id: str | None = None, include_general: bool = False) -> list[KnowledgeListItem]:
        """默认列出本人的资料；指定旅行时可显式包含个人通用资料。"""
        with self.db.connect() as conn:
            self.require_trip(conn, actor, trip_id)
            sql = """SELECT d.*,v.index_status FROM kb_documents d JOIN kb_document_versions v
            ON v.document_id=d.id AND v.version=d.active_version
            WHERE d.visibility='private' AND d.owner_id=? AND d.status='active'
            AND (d.trip_id IS NULL OR EXISTS(SELECT 1 FROM trips t WHERE t.id=d.trip_id AND t.owner_id=?))"""
            params = [actor.user_id, actor.user_id]
            if trip_id is not None:
                sql += " AND (d.trip_id=?" + (" OR d.trip_id IS NULL)" if include_general else ")")
                params.append(trip_id)
            rows = conn.execute(sql + " ORDER BY d.updated_at DESC,d.id", params).fetchall()
            return [KnowledgeListItem(**dict(row)) for row in rows]

    def jobs(self, actor: Actor, document_id: str) -> list[dict]:
        """索引状态属于私人资源，任务列表同样先校验正文权限。"""
        with self.db.connect() as conn:
            self._readable(conn, actor, document_id)
            rows = conn.execute(
                """SELECT id,job_type,expected_version,status,attempts,error_code,dedup_key FROM kb_jobs
                WHERE target_id=? AND owner_id=? ORDER BY expected_version DESC""", (document_id, actor.user_id)
            ).fetchall()
            return [{**dict(row), "embedding_fingerprint": row["dedup_key"].rsplit(":", 1)[-1]
                     if row["dedup_key"].count(":") == 3 else None} for row in rows]

    @staticmethod
    def index_write_allowed(conn: sqlite3.Connection, job_id: str, lease_token: str, now: str) -> bool:
        """worker 写回检查：旧版本、已删除、归属变化或过期租约均失败。

        必须在写回向量的同一个写事务内执行；持有任务 ID 本身不代表仍有写回权限。
        """
        return bool(conn.execute(
            """SELECT 1 FROM kb_jobs j JOIN kb_documents d ON d.id=j.target_id
            WHERE j.id=? AND j.status='running' AND j.lease_token=? AND j.lease_until>?
            AND d.status='active' AND d.active_version=j.expected_version
            AND ((d.visibility='private' AND d.owner_id=j.owner_id AND (d.trip_id IS NULL OR EXISTS
            (SELECT 1 FROM trips t WHERE t.id=d.trip_id AND t.owner_id=d.owner_id))) OR
            (d.visibility='public' AND j.owner_id IS NULL AND EXISTS
            (SELECT 1 FROM kb_document_versions v WHERE v.document_id=d.id AND v.version=d.active_version
             AND v.publication_status='published')))""",
            (job_id, lease_token, now)
        ).fetchone())

    def reference_available(self, actor: Actor, document_id: str, version: int, chunk_id: str | None = None,
                            *, trip_id: str | None = None) -> bool:
        """旧证据只允许当前版本进入后续模型上下文；历史全文由独立接口显式阅读。"""
        try:
            with self.db.connect() as conn:
                d = self._readable(conn, actor, document_id)
                if trip_id is not None and d["trip_id"] not in {None, trip_id}:
                    return False
                if d["active_version"] != version:
                    return False
                return chunk_id is None or bool(conn.execute(
                    "SELECT 1 FROM kb_chunks WHERE id=? AND document_id=? AND document_version=?",
                    (chunk_id, document_id, version),
                ).fetchone())
        except NotFoundError:
            return False

    def search_chunks(self, actor: Actor, query, space: str | None, limit: int) -> list[dict]:
        """先检查权限与业务范围，再读取当前片段和指定空间的向量。

        limit+1 仅用于检测超限；一旦超限就明确拒绝，绝不以截断后的集合冒充全库检索。
        个人通用资料可复用，未指定当前旅行时不检索任何旅行专用资料。
        """
        with self.db.connect() as conn:
            self._require_query_scope(conn, actor, query)
            private = "(d.visibility='private' AND d.owner_id=? AND (d.trip_id IS NULL OR d.trip_id=?))"
            public = "(d.visibility='public' AND v.publication_status='published')"
            where, params = [], [space or ""]
            if query.scope == "public":
                where.append(public)
            elif query.scope == "private":
                where.append(private)
                params.extend([actor.user_id, query.trip_id])
            else:
                where.append(f"({public} OR {private})")
                params.extend([actor.user_id, query.trip_id])
            if query.document_id:
                where.append("d.id=?")
                params.append(query.document_id)
            if query.city:
                where.append("d.city=?")
                params.append(query.city)
            if query.place_id:
                # 精确景点过滤只含已经建立景点关联的公共版本，未标注的私人资料不冒充匹配。
                where.append("EXISTS(SELECT 1 FROM kb_public_candidates pc WHERE pc.document_id=d.id AND pc.version=d.active_version AND pc.place_id=? AND pc.state='published')")
                params.append(query.place_id)
            sql = """SELECT c.*,d.title,d.visibility,d.owner_id,d.trip_id,d.source_url,v.published_at,
            v.last_checked_at,v.fetched_at,v.next_check_at,v.index_status,x.dimension,x.vector_blob,
            EXISTS(SELECT 1 FROM kb_vectors other WHERE other.chunk_id=c.id) AS has_other_vector
            FROM kb_documents d JOIN kb_document_versions v ON v.document_id=d.id AND v.version=d.active_version
            JOIN kb_chunks c ON c.document_id=d.id AND c.document_version=d.active_version
            LEFT JOIN kb_vectors x ON x.chunk_id=c.id AND x.embedding_fingerprint=?
            WHERE d.status='active' AND """ + " AND ".join(where)
            rows = conn.execute(sql + " ORDER BY c.document_id,c.ordinal LIMIT ?", [*params, limit + 1]).fetchall()
            if len(rows) > limit:
                raise AppError("资料范围过大，请指定城市或文档缩小范围", code="knowledge_scope_too_large", status_code=422)
            return [dict(row) for row in rows]

    @classmethod
    def _require_query_scope(cls, conn, actor, query) -> None:
        """空问题和正常问题使用同一授权规则，但空问题无需加载任何正文。"""
        cls.require_trip(conn, actor, query.trip_id)
        if query.place_id and not conn.execute("SELECT 1 FROM places WHERE id=?", (query.place_id,)).fetchone():
            raise NotFoundError("景点不存在")
        if query.document_id:
            doc = cls._readable(conn, actor, query.document_id)
            if doc["trip_id"] is not None and doc["trip_id"] != query.trip_id:
                raise NotFoundError("资料不适用于当前旅行")

    def validate_query_scope(self, actor, query) -> None:
        """只验证授权，不因空问题扫描语料、读取向量或触发容量错误。"""
        with self.db.connect() as conn:
            self._require_query_scope(conn, actor, query)
