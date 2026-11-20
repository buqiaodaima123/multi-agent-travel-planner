"""知识检索服务：权限前置过滤、统一 BM25、持久向量与可解释的名次融合。"""

from __future__ import annotations

from datetime import date, datetime, timezone
import json
from time import perf_counter

from app.retrieval.contracts import KnowledgeHit, KnowledgeQuery, KnowledgeSearchResult
from app.retrieval.embeddings import EmbeddingContractError, EmbeddingUnavailableError, validate_vector
from app.retrieval.ranking import bm25, cosine, rrf, has_body_support
from app.retrieval.relevance import vector_threshold
from app.retrieval.vector_codec import body_text, fingerprint, make_embedder, unpack_vector


class KnowledgeSearchService:
    """一次请求读取一个权限范围快照；不为文档冷启动现场生成向量。"""

    def __init__(self, repo, settings, *, embedder=None) -> None:
        """可注入提供方用于离线契约测试；没有跨用户共享的正文或查询向量缓存。"""
        self.repo, self.settings = repo, settings
        self.embedder = embedder if embedder is not None else make_embedder(settings)

    def search(self, actor, query: KnowledgeQuery) -> KnowledgeSearchResult:
        """生产接口使用混合模式，算法对照走 evaluate 而不是让模型决定内部评分参数。"""
        return self.evaluate(actor, query, strategy="hybrid")

    def evaluate(self, actor, query: KnowledgeQuery, *, strategy: str = "hybrid") -> KnowledgeSearchResult:
        """同一代码路径支持离线/实网比较；strategy 只由测试或服务端传入。"""
        if strategy not in {"bm25", "vector", "hybrid"}:
            raise ValueError("不支持的检索策略")
        started = perf_counter()
        result = KnowledgeSearchResult()
        if not query.query:
            self.repo.validate_query_scope(actor, query)
            result.status = "empty_query"
            result.elapsed_ms = int((perf_counter() - started) * 1000)
            return result
        spec, space = None, None
        try:
            spec = self.embedder.spec
            space = fingerprint(spec)
            result.embedding_fingerprint = space
        except EmbeddingUnavailableError as exc:
            result.degraded_reason = exc.code
        except EmbeddingContractError:
            result.degraded_reason = "embedding_contract_invalid"
        # 权限与业务过滤必须早于召回；不能先全局近邻再过滤私人数据。
        rows = self.repo.search_chunks(actor, query, space, self.settings.kb_max_chunks)
        result.scanned_chunks = len(rows)
        if not rows:
            result.status = "no_match"
            result.elapsed_ms = int((perf_counter() - started) * 1000)
            return result
        lexical, coverage = bm25([body_text(row) for row in rows], query.query)
        lexical = {i: score for i, score in lexical.items()
                   if coverage[i] >= self.settings.kb_keyword_min_coverage
                   and has_body_support(rows[i]["title"], rows[i]["text"], query.query)}
        semantic, indexed = {}, {}
        try:
            if spec is not None:
                for index, row in enumerate(rows):
                    if row["vector_blob"] is None:
                        continue
                    if row["dimension"] != spec.dimension:
                        raise EmbeddingContractError("索引维度与配置不匹配")
                    # 只保存紧凑 blob，不同时展开整个范围的 4096 维 Python 浮点元组。
                    if len(row["vector_blob"]) != spec.dimension * 4:
                        raise EmbeddingContractError("持久化向量长度不正确")
                    indexed[index] = row["vector_blob"]
                if len(indexed) == len(rows):
                    result.index_coverage = "complete"
                elif indexed:
                    result.index_coverage = "partial"
                if indexed and strategy != "bm25":
                    encode = getattr(self.embedder, "embed_query", self.embedder.embed)
                    result.embedding_calls = 1
                    vector = validate_vector(encode(query.query), spec.dimension)
                    if not any(vector) or fingerprint(self.embedder.spec) != space:
                        raise EmbeddingContractError("查询向量无效或空间发生变化")
                    semantic = {i: cosine(vector, unpack_vector(value, spec.dimension)) for i, value in indexed.items()}
                    threshold = vector_threshold(self.settings, space)
                    # 门槛未知时仅辅助已被关键词证据支持的候选，不能盲取全局最近邻凑满。
                    if threshold is None:
                        semantic = {i: score for i, score in semantic.items() if i in lexical and score > 0}
                        result.degraded_reason = "relevance_not_calibrated"
                    else:
                        semantic = {i: score for i, score in semantic.items() if score >= threshold}
                    result.mode = "hybrid"
                if not indexed:
                    result.degraded_reason = result.degraded_reason or (
                        "embedding_space_mismatch" if any(row["has_other_vector"] for row in rows) else "index_not_ready")
                elif result.index_coverage == "partial":
                    result.degraded_reason = result.degraded_reason or "index_partial"
        except EmbeddingUnavailableError as exc:
            semantic = {}
            result.mode, result.degraded_reason = "keyword_only", exc.code
        except EmbeddingContractError:
            semantic = {}
            result.mode, result.degraded_reason = "keyword_only", "embedding_contract_invalid"
        except Exception:
            semantic = {}
            result.mode, result.degraded_reason = "keyword_only", "embedding_unavailable"
        rankings = {}
        if strategy != "vector":
            rankings["keyword"] = sorted(lexical, key=lambda i: (-lexical[i], rows[i]["id"]))[:self.settings.kb_recall_k]
        if strategy != "bm25" and result.mode == "hybrid":
            rankings["vector"] = sorted(semantic, key=lambda i: (-semantic[i], rows[i]["id"]))[:self.settings.kb_recall_k]
        scores, ranks = rrf(rankings, self.settings.kb_rrf_constant)
        selected = []
        for index in sorted(scores, key=lambda i: (-scores[i], rows[i]["id"])):
            row = rows[index]
            if any(self._overlap(row, previous) for previous in selected):
                continue
            # 网络编码期间可能发生删除或编辑，再次校验当前版本后才返回正文。
            if not self.repo.reference_available(actor, row["document_id"], row["document_version"], row["id"], trip_id=query.trip_id):
                continue
            selected.append(row)
            result.items.append(self._hit(row, scores[index], ranks[index]))
            if len(result.items) >= query.top_k:
                break
        result.status = "ok" if result.items else "no_match"
        result.elapsed_ms = int((perf_counter() - started) * 1000)
        return result

    @staticmethod
    def _overlap(row: dict, previous: dict) -> bool:
        """同文档同版本的高度重叠内容只返回一次，跨来源不把相似主张合成一个事实。"""
        if (row["document_id"], row["document_version"]) != (previous["document_id"], previous["document_version"]):
            return False
        intersection = max(0, min(row["char_end"], previous["char_end"]) - max(row["char_start"], previous["char_start"]))
        shorter = min(row["char_end"] - row["char_start"], previous["char_end"] - previous["char_start"])
        return row["id"] == previous["id"] or intersection / max(1, shorter) >= 0.6 or row["text"] == previous["text"]

    def _hit(self, row: dict, score: float, ranks: dict) -> KnowledgeHit:
        """来源主张保留版本和位置；检查时间不能替代发布时间，也不证明实时有效。"""
        published = date.fromisoformat(row["published_at"]) if row["published_at"] else None
        freshness = "unknown" if published is None else (
            "stale" if (date.today() - published).days > self.settings.guide_stale_days else "current")
        if row["visibility"] == "public" and row.get("next_check_at"):
            # 公共来源按自己的检查周期报告时效；发布时间缺失仍留空，不能拿抓取时间替代。
            next_check = datetime.fromisoformat(row["next_check_at"])
            freshness = "stale" if next_check.tzinfo is None or next_check <= datetime.now(timezone.utc) else "current"
        citation = f"《{row['title']}》v{row['document_version']}#c{row['ordinal'] + 1}（字符 {row['char_start']}-{row['char_end']}）"
        return KnowledgeHit(**{
            key: row[key] for key in ("id", "document_id", "document_version", "ordinal", "text", "char_start", "char_end",
                                     "page", "chunker_version", "title", "visibility", "source_url", "last_checked_at")
        }, fetched_at=row.get("fetched_at"), next_check_at=row.get("next_check_at"),
           heading_path=json.loads(row["heading_path_json"]), published_at=published, freshness=freshness,
           citation=citation, channels=list(ranks), ranks=ranks, score=score)
