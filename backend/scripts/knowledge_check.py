"""真实知识检索验收：45 条合成标注，开发、回归和新保留分开，不读取业务库。"""

from __future__ import annotations

import argparse
from pathlib import Path
import sys
from time import perf_counter
import time
from uuid import uuid4

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND))

from app.config import Settings
from app.retrieval.embedding_provider import SiliconFlowEmbedder
from app.retrieval.embeddings import EmbeddingUnavailableError
from app.retrieval.indexing import IndexWorker
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.relevance import vector_threshold
from app.retrieval.search import KnowledgeSearchService
from app.retrieval.vector_codec import fingerprint, pack_vector, unpack_vector
from app.storage.db import Database, Repository
from tests.knowledge_goldens import DOCUMENTS, EVAL_ACTOR, goldens, seed_synthetic


class EvaluationEncoder:
    """测试专用预编码：比较排序算法时复用同一问题向量，编码耗时与请求数另行统计。"""

    def __init__(self, base) -> None:
        """缓存仅限本次合成评测，不传入生产检索实例或用户资料。"""
        self.base, self.queries = base, {}

    @property
    def spec(self):
        """始终使用真实提供方的完整空间标识。"""
        return self.base.spec

    def embed(self, text):
        """索引正文仍走真实服务。"""
        return self.base.embed(text)

    def embed_many(self, texts):
        """保留生产批量正文编码路径。"""
        return self.base.embed_many(texts)

    def embed_query(self, text):
        """算法比较阶段不额外访问服务；预热时已通过真实查询编码接口。"""
        return self.queries[text]


def metrics(search, cases, expected_ids, strategy):
    """相关性标注精确到版本 1、片段 1；无答案查询单独统计误召回率。"""
    recall = reciprocal = negatives = false_positives = 0
    elapsed = 0
    failures = []
    for case in cases:
        result = search.evaluate(EVAL_ACTOR, case.request(), strategy=strategy)
        elapsed += result.elapsed_ms
        if case.expected is None:
            negatives += 1
            false_positives += bool(result.items)
            if result.items:
                failures.append(case.id)
            continue
        rank = next((i for i, item in enumerate(result.items, 1)
                     if item.document_id == expected_ids[case.expected] and item.document_version == 1 and item.ordinal == 0), None)
        recall += rank is not None
        reciprocal += 1 / rank if rank else 0
        if rank is None:
            failures.append(case.id)
    positives = len(cases) - negatives
    return {"recall": recall / max(1, positives), "mrr": reciprocal / max(1, positives),
            "false_positive_rate": false_positives / max(1, negatives), "mean_ms": elapsed / max(1, len(cases)),
            "failures": failures}


def calibrate(repo, settings, encoder, cases, ids):
    """只用开发集选择门槛；相同最优区间取中点，减少贴着单一样例分数定值。"""
    values = []
    space = fingerprint(encoder.spec)
    for step in range(29):
        threshold = round(0.2 + step * 0.025, 4)
        configured = settings.model_copy(update={"kb_profile_fingerprint": space, "kb_vector_min_score": threshold})
        result = metrics(KnowledgeSearchService(repo, configured, embedder=encoder), cases, ids, "vector")
        objective = (-result["false_positive_rate"], result["recall"], result["mrr"])
        values.append((objective, threshold))
    best = max(item[0] for item in values)
    tied = [threshold for objective, threshold in values if objective == best]
    return (min(tied) + max(tied)) / 2


def main() -> int:
    """保存必要合成数据库到 work，结果只输出聊天可读文本，不创建评测报告。"""
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="真实 Embedding 知识检索验收")
    parser.add_argument("--use-profile", action="store_true", help="使用已登记门槛，不重新调参")
    parser.add_argument("--resume", type=Path, help="复用 work/knowledge-check 下已验证的合成评测数据库")
    args = parser.parse_args()
    settings = Settings()
    if settings.offline_demo or settings.effective_embedding_provider != "siliconflow" or not settings.embedding_configured:
        print("未执行：需要真实 SiliconFlow Embedding 配置，且关闭离线模式。")
        return 2
    # 延长本次独立验收的网络预算，不更改用户 .env 或生产请求超时。
    settings = settings.model_copy(update={"embedding_timeout_seconds": 30.0})
    root = (BACKEND.parent / "work" / "knowledge-check").resolve()
    directory = args.resume.resolve() if args.resume else root / uuid4().hex[:12]
    if args.resume and (directory.parent != root or not (directory / "synthetic.sqlite").is_file()):
        print("拒绝恢复：路径必须指向 work/knowledge-check 中现有合成测试目录。")
        return 2
    directory.mkdir(parents=True, exist_ok=True)
    repo = Repository(Database(directory / "synthetic.sqlite"))
    if args.resume:
        # 恢复前核对每份正文和数量，不能把任意业务库当成评测库发送到外部服务。
        with repo.db.connect() as conn:
            rows = conn.execute("SELECT d.id,d.title,v.content FROM kb_documents d JOIN kb_document_versions v ON v.document_id=d.id AND v.version=d.active_version").fetchall()
        if len(rows) != len(DOCUMENTS) or {(r["title"], r["content"]) for r in rows} != {(d[1], d[4]) for d in DOCUMENTS}:
            print("拒绝恢复：数据库不是预期的合成资料集。")
            return 2
        by_title = {row["title"]: row["id"] for row in rows}
        ids = {item[0]: by_title[item[1]] for item in DOCUMENTS}
    else:
        ids = seed_synthetic(repo)
    with repo.db.connect() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS synthetic_query_vectors
        (query TEXT NOT NULL,space TEXT NOT NULL,vector BLOB NOT NULL,PRIMARY KEY(query,space))""")
    base = SiliconFlowEmbedder(settings)
    encoder = EvaluationEncoder(base)
    kb = KnowledgeRepository(repo.db)
    clock = perf_counter()
    try:
        worker = IndexWorker(kb, settings, embedder=encoder)
        indexed = 0
        while outcome := worker.step():
            if outcome.status != "succeeded":
                print(f"索引验收未完成：{outcome.status} / {outcome.error_code}，请求数 {base.request_count}")
                return 2
            indexed += 1
        cases = goldens()
        print(f"索引完成：{indexed} 份合成资料；准备 {len(cases)} 条合成查询。", flush=True)
        for i, case in enumerate(cases, 1):
            with repo.db.connect() as conn:
                cached = conn.execute("SELECT vector FROM synthetic_query_vectors WHERE query=? AND space=?", (case.query, worker.space)).fetchone()
            if cached:
                encoder.queries[case.query] = unpack_vector(cached["vector"], base.spec.dimension)
            else:
                for attempt in range(3):
                    try:
                        encoder.queries[case.query] = base.embed_query(case.query)
                        break
                    except EmbeddingUnavailableError as exc:
                        if attempt == 2 or exc.code not in {"embedding_timeout", "embedding_rate_limited", "embedding_service_error", "embedding_unavailable"}:
                            raise
                        time.sleep(2 ** attempt)
                with repo.db.connect() as conn:
                    conn.execute("INSERT OR REPLACE INTO synthetic_query_vectors VALUES (?,?,?)",
                                 (case.query, worker.space, pack_vector(encoder.queries[case.query], base.spec.dimension)))
            if i % 5 == 0:
                print(f"真实问题编码：{i}/{len(cases)}", flush=True)
        encoding_seconds = perf_counter() - clock
        if not args.use_profile:
            threshold = calibrate(kb, settings, encoder, [case for case in cases if case.split == "dev"], ids)
            settings = settings.model_copy(update={"kb_profile_fingerprint": worker.space, "kb_vector_min_score": threshold})
            print(f"开发集门槛：{threshold:.4f}；空间：{worker.space}", flush=True)
        elif vector_threshold(settings, worker.space) is None:
            print("验收未完成：当前空间没有已登记门槛，请先使用开发集校准。")
            return 2
        search = KnowledgeSearchService(kb, settings, embedder=encoder)
        hybrid_checks = []
        for split in ("dev", "regression", "holdout"):
            chosen = [case for case in cases if case.split == split]
            for strategy in ("bm25", "vector", "hybrid"):
                result = metrics(search, chosen, ids, strategy)
                print(f"{split} / {strategy}: Recall@6={result['recall']:.3f}，MRR={result['mrr']:.3f}，"
                      f"无答案误召回率={result['false_positive_rate']:.3f}，排序均耗时={result['mean_ms']:.1f}ms，失败项={result['failures']}", flush=True)
                if strategy == "hybrid":
                    hybrid_checks.append(result)
        print(f"真实 Embedding 请求：{base.request_count}；索引及查询编码耗时：{encoding_seconds:.1f}s；"
              "算法比较复用相同预编码向量，排序耗时不含网络；未读取用户业务资料。", flush=True)
        return 0 if all(result["recall"] >= 0.9 and result["false_positive_rate"] == 0 for result in hybrid_checks) else 1
    except Exception as exc:
        print(f"实网验收未完成：{getattr(exc, 'code', type(exc).__name__)}；请求数 {base.request_count}；"
              f"合成断点目录：{directory}。未回显正文或服务响应。")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
