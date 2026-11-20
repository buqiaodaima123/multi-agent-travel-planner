"""知识索引执行器：批量编码、持久化复用及租约保护下的原子写回。"""

from __future__ import annotations

from dataclasses import dataclass

from app.retrieval.embeddings import EmbeddingContractError, EmbeddingUnavailableError
from app.retrieval.jobs import IndexQueue
from app.retrieval.vector_codec import body_text, fingerprint, make_embedder, pack_vector, unpack_vector


@dataclass(frozen=True)
class IndexOutcome:
    """可展示的执行结果只含 ID、数量和稳定错误码，不回显私人正文或服务响应。"""

    job_id: str
    status: str
    encoded_chunks: int = 0
    reused_chunks: int = 0
    error_code: str | None = None


class IndexWorker:
    """单独进程运行；不从 Web 请求中隐式启动线程或依赖仅存在内存中的队列。"""

    def __init__(self, repo, settings, *, embedder=None, clock=None) -> None:
        """固定本实例的编码空间；修改模型配置后重新启动 worker。"""
        self.repo, self.settings = repo, settings
        self.embedder = embedder if embedder is not None else make_embedder(settings)
        self.queue = IndexQueue(repo, settings, clock=clock)
        self.spec = self.embedder.spec
        self.space = fingerprint(self.spec)
        self.queue.reconcile(self.space)

    def _read(self, job):
        """服务身份只读取任务明确绑定的目标；网络请求前结束读事务。"""
        with self.repo.db.connect() as conn:
            if not self.repo.index_write_allowed(conn, job.id, job.token, self.queue.clock().isoformat()):
                return None, {}
            chunks = conn.execute(
                """SELECT c.*,d.title FROM kb_chunks c JOIN kb_documents d ON d.id=c.document_id
                WHERE c.document_id=? AND c.document_version=? ORDER BY ordinal""", (job.target_id, job.expected_version)
            ).fetchall()
            # 仅复用同一文档当前或紧邻上一版本，避免无限展开历史版本的向量缓存。
            # 缓存未命中只会重新编码，不影响正文权威性；绝不跨用户或公共发布复用。
            title_expr = "v.metadata_json::jsonb->>'title'" if self.repo.db.dialect == "postgres" else "json_extract(v.metadata_json,'$.title')"
            previous = conn.execute(
                f"""SELECT c.*,{title_expr} AS title,x.dimension,x.vector_blob
                FROM kb_vectors x JOIN kb_chunks c ON c.id=x.chunk_id JOIN kb_document_versions v
                ON v.document_id=c.document_id AND v.version=c.document_version
                WHERE c.document_id=? AND x.embedding_fingerprint=? AND c.document_version IN (?,?)""",
                (job.target_id, self.space, job.expected_version, max(1, job.expected_version - 1))
            ).fetchall()
            reusable = {}
            for row in previous:
                if row["dimension"] != self.spec.dimension:
                    raise EmbeddingContractError("持久化向量维度与模型空间不一致")
                unpack_vector(row["vector_blob"], self.spec.dimension)
                reusable[(body_text(dict(row)), row["chunker_version"])] = row["vector_blob"]
            return [dict(row) for row in chunks], reusable

    def step(self) -> IndexOutcome | None:
        """执行一个可领取任务；无任务返回 None，供 CLI 控制轮询或单次退出。"""
        if fingerprint(self.embedder.spec) != self.space:
            raise EmbeddingContractError("worker 运行期间编码空间发生变化")
        job = self.queue.claim(self.space)
        if job is None:
            self.queue.reconcile(self.space)
            job = self.queue.claim(self.space)
        if job is None:
            return None
        try:
            chunks, reusable = self._read(job)
            if chunks is None:
                return IndexOutcome(job.id, "lease_lost")
            if not chunks:
                raise EmbeddingUnavailableError("embedding_input_invalid")
            blobs, missing, texts = {}, [], []
            for chunk in chunks:
                text = body_text(chunk)
                key = (text, chunk["chunker_version"])
                if key in reusable:
                    blobs[chunk["id"]] = reusable[key]
                else:
                    missing.append(chunk)
                    texts.append(text)
            if texts:
                batch = getattr(self.embedder, "embed_many", None)
                vectors = batch(texts) if batch else [self.embedder.embed(text) for text in texts]
                if len(vectors) != len(missing):
                    raise EmbeddingContractError("编码数量与分块数量不一致")
                for chunk, vector in zip(missing, vectors):
                    blobs[chunk["id"]] = pack_vector(vector, self.spec.dimension)
            if fingerprint(self.embedder.spec) != self.space:
                raise EmbeddingContractError("编码期间模型空间发生变化")
            with self.repo.transaction() as conn:
                if not self.repo.index_write_allowed(conn, job.id, job.token, self.queue.clock().isoformat()):
                    return IndexOutcome(job.id, "lease_lost")
                now = self.queue.clock().isoformat()
                conn.executemany(
                    """INSERT INTO kb_vectors(chunk_id,embedding_fingerprint,dimension,vector_blob,created_at)
                    VALUES (?,?,?,?,?) ON CONFLICT(chunk_id,embedding_fingerprint) DO UPDATE SET
                    dimension=excluded.dimension,vector_blob=excluded.vector_blob,created_at=excluded.created_at""",
                    [(chunk_id, self.space, self.spec.dimension, blob, now) for chunk_id, blob in blobs.items()],
                )
                conn.execute("UPDATE kb_document_versions SET index_status='ready' WHERE document_id=? AND version=?",
                             (job.target_id, job.expected_version))
                conn.execute("UPDATE kb_jobs SET status='succeeded',lease_token=NULL,lease_until=NULL WHERE id=?", (job.id,))
            return IndexOutcome(job.id, "succeeded", len(missing), len(chunks) - len(missing))
        except EmbeddingContractError:
            code, retryable = "embedding_contract_invalid", False
        except EmbeddingUnavailableError as exc:
            code = exc.code
            retryable = code in {"embedding_timeout", "embedding_rate_limited", "embedding_unavailable", "embedding_service_error"}
        except Exception:
            # 未知异常只记分类，不把 SQL、正文或外部响应写进任务错误字段；不盲目重试。
            code, retryable = "index_internal_error", False
        status = self.queue.fail(job, code, retryable=retryable)
        return IndexOutcome(job.id, status, error_code=code)
