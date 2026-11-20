"""持久化索引队列：事务领取、租约恢复、有限重试与不带正文的任务状态。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.retrieval.repository import KnowledgeRepository


@dataclass(frozen=True)
class IndexJob:
    """worker 只获得该任务的目标、预期版本和归属能力，不继承用户请求上下文。"""

    id: str
    target_id: str
    owner_id: str | None
    expected_version: int
    token: str
    attempts: int
    fingerprint: str


class IndexQueue:
    """队列操作只供内部 worker 使用；普通 HTTP 用户没有领取全局任务的入口。"""

    def __init__(self, repo: KnowledgeRepository, settings, *, clock=None) -> None:
        """注入时钟以验证租约超时和重启恢复，不让自动测试真实等待数分钟。"""
        self.repo, self.settings = repo, settings
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def reconcile(self, space: str) -> int:
        """为当前模型空间补齐重建任务；模型切换会产生独立任务，不借用旧空间状态。"""
        count = 0
        with self.repo.transaction() as conn:
            docs = conn.execute(
                """SELECT d.*,v.publication_status FROM kb_documents d JOIN kb_document_versions v
                ON v.document_id=d.id AND v.version=d.active_version WHERE d.status='active'
                AND ((d.visibility='private' AND (d.trip_id IS NULL OR EXISTS
                (SELECT 1 FROM trips t WHERE t.id=d.trip_id AND t.owner_id=d.owner_id)))
                OR (d.visibility='public' AND v.publication_status='published'))"""
            ).fetchall()
            for doc in docs:
                generic = f"index:{doc['id']}:{doc['active_version']}"
                key = generic + ":" + space
                # 新文档的通用意图在领取时绑定空间，避免为同一空间建立两份任务。
                if conn.execute("SELECT 1 FROM kb_jobs WHERE dedup_key IN (?,?)", (generic, key)).fetchone():
                    continue
                conn.execute(
                    """INSERT INTO kb_jobs(id,job_type,target_id,owner_id,expected_version,dedup_key,status,next_attempt_at)
                    VALUES (?,'index',?,?,?,?,'pending',?)""",
                    (key, doc["id"], doc["owner_id"], doc["active_version"], key, self.clock().isoformat()),
                )
                count += 1
        return count

    def claim(self, space: str) -> IndexJob | None:
        """同一事务内回收过期租约并领取；租约令牌使旧执行者不能冒充新执行者写回。"""
        now = self.clock()
        with self.repo.transaction() as conn:
            conn.execute(
                """UPDATE kb_jobs SET status='cancelled',lease_token=NULL,lease_until=NULL
                WHERE status IN ('pending','running') AND NOT EXISTS
                (SELECT 1 FROM kb_documents d JOIN kb_document_versions v ON v.document_id=d.id AND v.version=d.active_version
                 WHERE d.id=kb_jobs.target_id AND d.active_version=kb_jobs.expected_version AND d.status='active'
                 AND ((d.visibility='public' AND kb_jobs.owner_id IS NULL AND v.publication_status='published') OR
                 (d.visibility='private' AND d.owner_id=kb_jobs.owner_id AND (d.trip_id IS NULL OR EXISTS
                 (SELECT 1 FROM trips t WHERE t.id=d.trip_id AND t.owner_id=d.owner_id)))))"""
            )
            conn.execute(
                """UPDATE kb_jobs SET status='failed',error_code='lease_retries_exhausted',lease_token=NULL,lease_until=NULL
                WHERE status='running' AND lease_until<=? AND attempts>=?""",
                (now.isoformat(), self.settings.kb_max_retries + 1),
            )
            conn.execute(
                """UPDATE kb_document_versions SET index_status='failed' WHERE EXISTS
                (SELECT 1 FROM kb_jobs j JOIN kb_documents d ON d.id=j.target_id
                WHERE j.target_id=kb_document_versions.document_id AND j.expected_version=kb_document_versions.version
                AND d.active_version=j.expected_version AND j.status='failed' AND j.error_code='lease_retries_exhausted')"""
            )
            row = conn.execute(
                """SELECT * FROM kb_jobs WHERE job_type='index'
                AND (dedup_key='index:'||target_id||':'||expected_version OR dedup_key LIKE ?)
                AND ((status='pending' AND next_attempt_at<=?) OR (status='running' AND lease_until<=?))
                ORDER BY next_attempt_at,id LIMIT 1""", ("%:" + space, now.isoformat(), now.isoformat())
            ).fetchone()
            if row is None:
                return None
            token = uuid4().hex
            key = f"index:{row['target_id']}:{row['expected_version']}:{space}"
            conn.execute(
                """UPDATE kb_jobs SET status='running',dedup_key=?,attempts=attempts+1,lease_token=?,lease_until=?,error_code=NULL WHERE id=?""",
                (key, token, (now + timedelta(seconds=self.settings.kb_lease_seconds)).isoformat(), row["id"]),
            )
            conn.execute("UPDATE kb_document_versions SET index_status='pending' WHERE document_id=? AND version=?",
                         (row["target_id"], row["expected_version"]))
            return IndexJob(row["id"], row["target_id"], row["owner_id"], row["expected_version"], token, row["attempts"] + 1, space)

    def fail(self, job: IndexJob, code: str, *, retryable: bool) -> str:
        """只有临时错误有限重试；鉴权、输入或契约错误保留为失败，不反复付费调用。"""
        now = self.clock()
        retry = retryable and job.attempts <= self.settings.kb_max_retries
        status = "pending" if retry else "failed"
        with self.repo.transaction() as conn:
            if not self.repo.index_write_allowed(conn, job.id, job.token, now.isoformat()):
                return "lease_lost"
            conn.execute(
                """UPDATE kb_jobs SET status=?,error_code=?,next_attempt_at=?,lease_until=NULL,lease_token=NULL WHERE id=?""",
                (status, code, (now + timedelta(seconds=self.settings.kb_retry_seconds * 2 ** (job.attempts - 1))).isoformat(), job.id),
            )
            conn.execute("UPDATE kb_document_versions SET index_status=? WHERE document_id=? AND version=?",
                         ("pending" if retry else "failed", job.target_id, job.expected_version))
        return status

    def status_counts(self, space: str) -> dict[str, int]:
        """单次 CLI 退出前检查当前空间是否真的处理完成，不把延迟重试当成成功。"""
        with self.repo.db.connect() as conn:
            rows = conn.execute(
                """SELECT j.status,COUNT(*) AS n FROM kb_jobs j JOIN kb_documents d ON d.id=j.target_id
                WHERE d.status='active' AND d.active_version=j.expected_version
                AND j.dedup_key LIKE ? GROUP BY j.status""", ("%:" + space,)
            ).fetchall()
        return {row["status"]: row["n"] for row in rows}
