"""知识库结构与一次性旧资料迁移；由数据库结构升级事务统一调用。"""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3

from app.retrieval.chunking import chunk_document

KB_SCHEMA = """
CREATE TABLE IF NOT EXISTS kb_documents (
    id TEXT PRIMARY KEY,
    visibility TEXT NOT NULL CHECK (visibility IN ('private','public')),
    owner_id TEXT,
    trip_id TEXT REFERENCES trips(id),
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_kind TEXT NOT NULL,
    source_url TEXT,
    canonical_url TEXT,
    city TEXT,
    active_version INTEGER NOT NULL CHECK (active_version >= 1),
    status TEXT NOT NULL CHECK (status IN ('active','quarantined')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK ((visibility='public' AND owner_id IS NULL AND trip_id IS NULL)
        OR (visibility='private' AND owner_id IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS idx_kb_docs_scope ON kb_documents(visibility,owner_id,trip_id,status);
CREATE INDEX IF NOT EXISTS idx_kb_docs_city ON kb_documents(city,status);
CREATE TABLE IF NOT EXISTS kb_document_versions (
    document_id TEXT NOT NULL REFERENCES kb_documents(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK (version >= 1),
    content TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    metadata_json TEXT NOT NULL,
    published_at TEXT,
    fetched_at TEXT,
    last_checked_at TEXT,
    next_check_at TEXT,
    publication_status TEXT NOT NULL CHECK (publication_status IN ('private','candidate','published','quarantined')),
    index_status TEXT NOT NULL CHECK (index_status IN ('pending','ready','failed','superseded','quarantined')),
    PRIMARY KEY (document_id,version)
);
CREATE TABLE IF NOT EXISTS kb_chunks (
    id TEXT PRIMARY KEY,
    document_id TEXT NOT NULL,
    document_version INTEGER NOT NULL,
    ordinal INTEGER NOT NULL,
    text TEXT NOT NULL,
    heading_path_json TEXT NOT NULL,
    char_start INTEGER NOT NULL CHECK (char_start >= 0),
    char_end INTEGER NOT NULL CHECK (char_end > char_start),
    page INTEGER,
    chunker_version TEXT NOT NULL,
    FOREIGN KEY (document_id,document_version) REFERENCES kb_document_versions(document_id,version) ON DELETE CASCADE,
    UNIQUE(document_id,document_version,ordinal)
);
CREATE INDEX IF NOT EXISTS idx_kb_chunks_version ON kb_chunks(document_id,document_version);
CREATE TABLE IF NOT EXISTS kb_vectors (
    chunk_id TEXT NOT NULL REFERENCES kb_chunks(id) ON DELETE CASCADE,
    embedding_fingerprint TEXT NOT NULL,
    dimension INTEGER NOT NULL CHECK (dimension > 0),
    vector_blob BLOB NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(chunk_id,embedding_fingerprint)
);
CREATE TABLE IF NOT EXISTS kb_jobs (
    id TEXT PRIMARY KEY,
    job_type TEXT NOT NULL,
    target_id TEXT NOT NULL,
    owner_id TEXT,
    expected_version INTEGER NOT NULL,
    dedup_key TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL CHECK (status IN ('pending','running','succeeded','failed','cancelled')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    lease_until TEXT,
    lease_token TEXT,
    error_code TEXT
);
CREATE INDEX IF NOT EXISTS idx_kb_jobs_pending ON kb_jobs(status,next_attempt_at,lease_until);
CREATE INDEX IF NOT EXISTS idx_kb_jobs_target ON kb_jobs(target_id,expected_version);
"""


def utc_now() -> str:
    """系统采集、更新与任务时间统一为带 UTC 时区的 ISO 时间。"""
    return datetime.now(timezone.utc).isoformat()


def insert_chunks(conn: sqlite3.Connection, chunks) -> None:
    """批量保存某个确定正文版本的片段；调用方持有整个版本切换事务。"""
    conn.executemany(
        """INSERT INTO kb_chunks
        (id,document_id,document_version,ordinal,text,heading_path_json,char_start,char_end,page,chunker_version)
        VALUES (?,?,?,?,?,?,?,?,?,?)""",
        [(c.id, c.document_id, c.document_version, c.ordinal, c.text,
          json.dumps(c.heading_path, ensure_ascii=False), c.char_start, c.char_end, c.page, c.chunker_version) for c in chunks],
    )


def enqueue_index(conn: sqlite3.Connection, document_id: str, owner_id: str | None, version: int) -> None:
    """与正文一同提交索引意图，由独立 worker 领取；请求中不调用 Embedding。"""
    key = f"index:{document_id}:{version}"
    conn.execute(
        """INSERT INTO kb_jobs(id,job_type,target_id,owner_id,expected_version,dedup_key,status,next_attempt_at)
        VALUES (?,?,?,?,?,?,'pending',?)""",
        (key, "index", document_id, owner_id, version, key, utc_now()),
    )


def migrate_legacy_documents(conn: sqlite3.Connection) -> None:
    """保留旧文档 ID 和可还原的旧片段，建立私人版本 1，不推断为公共知识。

    trips.owner_id 的默认值仅代表现有本地单用户数据库。无旅行或无明确归属的
    文档隔离保存，普通读取不会返回。旧表暂留作迁移核对，不再参与业务读写。
    """
    rows = conn.execute(
        """SELECT d.*,t.owner_id AS trip_owner FROM documents d
        LEFT JOIN trips t ON t.id=d.trip_id"""
    ).fetchall()
    for row in rows:
        owner = row["trip_owner"]
        known = bool(owner and owner.strip())
        status = "active" if known else "quarantined"
        owner = owner if known else "legacy_unassigned"
        if conn.execute("SELECT 1 FROM kb_documents WHERE id=?", (row["id"],)).fetchone():
            continue
        content = row["content"]
        timestamp = row["created_at"] or utc_now()
        conn.execute(
            """INSERT INTO kb_documents
            (id,visibility,owner_id,trip_id,title,kind,source_kind,active_version,status,created_at,updated_at)
            VALUES (?,'private',?,?,?,?,?,1,?,?,?)""",
            (row["id"], owner, row["trip_id"] if known else None, row["title"], row["kind"],
             row["source"], status, timestamp, timestamp),
        )
        metadata = {"title": row["title"], "kind": row["kind"], "source_kind": row["source"],
                    "source_url": None, "city": None}
        conn.execute(
            """INSERT INTO kb_document_versions
            (document_id,version,content,content_hash,metadata_json,published_at,publication_status,index_status)
            VALUES (?,1,?,?,?,?,?,?)""",
            (row["id"], content, sha256(content.encode()).hexdigest(), json.dumps(metadata, ensure_ascii=False),
             row["published_at"], "private" if known else "quarantined", "pending" if known else "quarantined"),
        )
        old_chunks = conn.execute("SELECT * FROM chunks WHERE document_id=? ORDER BY ordinal", (row["id"],)).fetchall()
        if old_chunks:
            # 旧代码曾 strip 正文而不收紧区间；优先在旧区间中找到精确文本并修正边界。
            from app.retrieval.contracts import KnowledgeChunk
            migrated = []
            for c in old_chunks:
                start = content.find(c["text"], c["char_start"], c["char_end"])
                if start < 0 or not c["text"]:
                    raise ValueError(f"旧片段无法定位，迁移已回滚：{c['id']}")
                migrated.append(KnowledgeChunk(
                    id=c["id"], document_id=row["id"], document_version=1, ordinal=c["ordinal"], text=c["text"],
                    char_start=start, char_end=start + len(c["text"]), page=c["page"], chunker_version="legacy-v1",
                ))
        else:
            migrated = chunk_document(row["id"], 1, content)
        insert_chunks(conn, migrated)
        if known:
            enqueue_index(conn, row["id"], owner, 1)
