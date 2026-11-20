"""旅行资料兼容适配：版本化私人存储、统一混合检索与原位置引用。

全文阅读与混合检索分开；两者复用知识库当前版本，并保留
文档、片段编号与字符位置。检索结果仍是来源文档主张，不等于已核验事实。
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Callable, Iterable

from app.config import Settings
from app.errors import InputError
from pydantic import ValidationError
from app.auth import current_actor
from app.retrieval.chunking import chunk_document
from app.retrieval.contracts import PrivateDocumentInput, KnowledgeQuery, KnowledgeSearchResult
from app.retrieval.ingestion import DocumentService
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.search import KnowledgeSearchService
from app.domain.models import (
    DocumentRecord,
    Evidence,
    EvidenceStatus,
    FactType,
    RetrievedChunk,
)
from app.storage.db import Repository

SHORT_DOC_THRESHOLD = 700


class DocumentStore:
    def __init__(self, repo: Repository, settings: Settings) -> None:
        self.repo = repo
        self.settings = settings
        self.documents = DocumentService(KnowledgeRepository(repo.db))
        self.search_service = KnowledgeSearchService(self.documents.repo, settings)

    def add_document(
        self,
        trip_id: str,
        *,
        title: str,
        content: str,
        kind: str = "guide",
        source: str = "paste",
        published_at: date | None = None,
    ) -> DocumentRecord:
        content = content.replace("\r\n", "\n").replace("\r", "\n").strip()
        if not content:
            raise InputError("文档内容为空")
        doc = DocumentRecord(
            trip_id=trip_id,
            title=title.strip() or "未命名资料",
            kind=kind,
            source=source,
            content=content,
            published_at=published_at,
        )
        try:
            request = PrivateDocumentInput(trip_id=trip_id, title=doc.title, content=content, kind=kind,
                                           source_kind=source, published_at=published_at)
        except ValidationError as exc:
            raise InputError("资料字段不合法，请检查标题、正文长度和来源") from exc
        saved = self.documents.create_private(current_actor(), request)
        return self.repo._knowledge_record(saved)

    def _chunk(self, doc: DocumentRecord) -> list[dict[str, object]]:
        """兼容调用统一使用新切块器，不维护第二套字符位置算法。"""
        return [chunk.model_dump() for chunk in chunk_document(doc.id, doc.version, doc.content)]

    def retrieve(
        self, trip_id: str, query: str, *, k: int = 6, document_id: str | None = None,
        on_result: Callable[[KnowledgeSearchResult], None] | None = None,
    ) -> list[RetrievedChunk]:
        """兼容工作流的薄适配层，关键词与向量均由统一检索服务执行。"""
        self.repo.require_trip(trip_id)
        if k <= 0:
            return []
        result = self.search_service.search(current_actor(), KnowledgeQuery(
            query=query, trip_id=trip_id, document_id=document_id, top_k=min(k, 20),
        ))
        if on_result:
            on_result(result)
        return [RetrievedChunk(
            chunk_id=hit.id, document_id=hit.document_id, document_version=hit.document_version,
            source_url=hit.source_url, visibility=hit.visibility, title=hit.title, ordinal=hit.ordinal,
            text=hit.text, char_start=hit.char_start, char_end=hit.char_end, page=hit.page,
            score=hit.score, citation=hit.citation, published_at=hit.published_at,
            stale=hit.freshness != "current", channels=hit.channels, ranks=hit.ranks,
        ) for hit in result.items]

    def read_document(self, trip_id: str, document_id: str) -> list[RetrievedChunk]:
        """显式阅读全文，用于短攻略评审；不会把无关短文档当作检索命中。"""
        self.repo.require_trip(trip_id)
        doc = self.repo.get_document(document_id)
        if not doc or doc.trip_id not in {"", trip_id}:
            from app.errors import NotFoundError
            raise NotFoundError("资料不存在或不适用于当前旅行")
        return [self._to_chunk(doc, chunk, 1.0) for chunk in self.repo.list_chunks(document_id)]

    def _to_chunk(self, doc: DocumentRecord, chunk: dict[str, object], score: float) -> RetrievedChunk:
        ordinal = int(chunk["ordinal"])  # type: ignore[arg-type]
        page = chunk.get("page")
        citation = f"《{doc.title}》v{doc.version}#c{ordinal + 1}（字符 {chunk['char_start']}-{chunk['char_end']}"
        citation += f"，第 {page} 页）" if page else "）"
        stale = self.is_stale(doc)
        return RetrievedChunk(
            chunk_id=str(chunk["id"]),
            document_id=doc.id,
            document_version=doc.version,
            source_url=doc.source_url,
            visibility=doc.visibility,
            title=doc.title,
            ordinal=ordinal,
            text=str(chunk["text"]),
            char_start=int(chunk["char_start"]),  # type: ignore[arg-type]
            char_end=int(chunk["char_end"]),  # type: ignore[arg-type]
            page=int(page) if page else None,
            score=round(score, 4),
            citation=citation,
            published_at=doc.published_at,
            stale=stale,
        )

    def is_stale(self, doc: DocumentRecord) -> bool:
        if not doc.published_at:
            return True
        return (date.today() - doc.published_at).days > self.settings.guide_stale_days

    def evidence_for_chunks(self, trip_id: str, chunks: Iterable[RetrievedChunk], *, query: str = "") -> list[Evidence]:
        self.repo.require_trip(trip_id)
        evidence: list[Evidence] = []
        for chunk in chunks:
            # 检索之后、证据组装之前仍可能发生编辑或删除；旧片段不能重新进入上下文。
            doc = self.repo.get_document(chunk.document_id)
            if not doc or doc.trip_id not in {"", trip_id} or doc.version != chunk.document_version:
                continue
            stale_note = ""
            if chunk.stale:
                stale_note = "；发布日期缺失或超过时效阈值，可信度降低"
            evidence.append(
                Evidence(
                    id=f"ev_{trip_id}_{chunk.chunk_id}",
                    trip_id=trip_id,
                    kind="document",
                    title=f"{chunk.title} · 片段 {chunk.ordinal + 1}",
                    summary=chunk.text[:300],
                    status=EvidenceStatus.OK,
                    fact_type=FactType.PUBLIC_DOCUMENT if chunk.visibility == "public" else FactType.USER_DOCUMENT,
                    source_name=f"{'公共资料' if chunk.visibility == 'public' else '用户资料'}：{chunk.title}",
                    source_url=chunk.source_url,
                    retrieved_at=datetime.now().replace(microsecond=0),
                    citation=chunk.citation,
                    query=query,
                    stale=chunk.stale,
                    payload={
                        "document_id": chunk.document_id,
                        "document_version": chunk.document_version,
                        "chunk_id": chunk.chunk_id,
                        "ordinal": chunk.ordinal,
                        "text": chunk.text,
                        "char_start": chunk.char_start,
                        "char_end": chunk.char_end,
                        "page": chunk.page,
                        "published_at": chunk.published_at.isoformat() if chunk.published_at else None,
                        "claim": True,
                        "visibility": chunk.visibility,
                        "channels": chunk.channels,
                        "ranks": chunk.ranks,
                        "stale": chunk.stale,
                        "note": "来源文档主张，未核验" + stale_note,
                    },
                )
            )
        return evidence
