"""检索接线验收：Research 事件、攻略模型实际输入和跨旅行证据身份。"""

from __future__ import annotations

from app.auth import Actor, actor_scope
from app.agents.research import ResearchAgent, ResearchResult
from app.domain.models import FactType, Trip, TripRequirements
from app.retrieval.contracts import PrivateDocumentInput
from app.retrieval.guide_review import GuideReviewOut
from app.retrieval.indexing import IndexWorker
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.search import KnowledgeSearchService
from app.retrieval.vector_codec import fingerprint
from app.tools.base import RunContext
from tests.test_knowledge_indexing import ControlledEncoder


def connect(repo, store, settings):
    """只替换编码器，保持 SQL、检索、适配和证据路径均为生产实现。"""
    encoder = ControlledEncoder()
    settings = settings.model_copy(update={"kb_profile_fingerprint": fingerprint(encoder.spec), "kb_vector_min_score": 0.8})
    store.search_service = KnowledgeSearchService(KnowledgeRepository(repo.db), settings, embedder=encoder)
    return encoder, settings


def test_research_records_retrieval_status_and_versioned_evidence(repo, store, settings):
    """查询编码成功后，Research 真正使用片段并留下不含正文的状态事件。"""
    encoder, settings = connect(repo, store, settings)
    trip = repo.create_trip(Trip())
    repo.create_run("research_kb_run", trip.id, "offline", "v2")
    doc = store.add_document(trip.id, title="通行", content="轮椅可以使用平缓坡道")
    IndexWorker(store.documents.repo, settings, embedder=encoder).step()
    result = ResearchResult()
    runtime = RunContext(repo, trip.id, "research_kb_run", mode="offline")
    ResearchAgent(settings, store, None)._collect_documents(
        TripRequirements(destination_city="成都"), runtime, result, message="mobility")
    assert result.evidence[0].payload["document_id"] == doc.id
    assert result.evidence[0].payload["document_version"] == 1
    assert "vector" in result.evidence[0].payload["channels"]
    event = next(event for event in repo.list_events(trip.id) if event.event_type == "knowledge_retrieval")
    assert event.payload["mode"] == "hybrid" and event.payload["index_coverage"] == "complete"
    assert "items" not in event.payload and "轮椅" not in str(event.payload)


def test_guide_model_receives_current_citations_and_retrieval_metadata(repo, store, settings, guide_service, monkeypatch):
    """检查实际传给模型入口的 payload，而不止检查文档里声称已接入。"""
    encoder, settings = connect(repo, store, settings)
    trip = repo.create_trip(Trip())
    repo.create_run("guide_kb_run", trip.id, "offline", "v2")
    doc = store.add_document(trip.id, title="通行", content="轮椅可以使用平缓坡道")
    IndexWorker(store.documents.repo, settings, embedder=encoder).step()
    metadata = {}
    chunks = store.retrieve(trip.id, "mobility", on_result=lambda result: metadata.update(result.model_dump(exclude={"items"})))
    captured = {}
    class CaptureClient:
        """只替代网络模型，资料、检索与评审消息组装均使用真实代码。"""
        def __init__(self, *args):
            """接受生产客户端构造参数，不建立连接。"""
        def invoke_json(self, **kwargs):
            """保留实际模型输入供断言。"""
            captured.update(kwargs)
            return GuideReviewOut(summary="合成评审")
    monkeypatch.setattr("app.retrieval.guide_review.LLMClient", CaptureClient)
    guide_service._llm_review(trip.id, repo.get_document(doc.id), TripRequirements(), {}, [], chunks,
                             RunContext(repo, trip.id, "guide_kb_run"), metadata)
    payload = captured["payload"]
    assert payload["document"]["id"] == doc.id and payload["document"]["version"] == 1
    assert payload["chunks"][0]["document_version"] == 1 and "v1#c1" in payload["chunks"][0]["citation"]
    assert payload["retrieval"]["mode"] == "hybrid"


def test_shared_public_chunk_does_not_overwrite_another_users_trip_evidence(repo, store, settings):
    """同一公共来源被两位用户复用时，证据 ID 仍绑定各自旅行与权限。"""
    encoder, settings = connect(repo, store, settings)
    doc = store.documents.create_private(Actor("local_user"), PrivateDocumentInput(title="公共通行", content="轮椅平缓坡道"))
    with store.documents.repo.transaction() as conn:
        conn.execute("UPDATE kb_documents SET visibility='public',owner_id=NULL WHERE id=?", (doc.id,))
        conn.execute("UPDATE kb_document_versions SET publication_status='published' WHERE document_id=?", (doc.id,))
        conn.execute("UPDATE kb_jobs SET owner_id=NULL WHERE target_id=?", (doc.id,))
    IndexWorker(store.documents.repo, settings, embedder=encoder).step()
    evidence_ids = []
    for actor in (Actor("alice"), Actor("bob")):
        with actor_scope(actor):
            trip = repo.create_trip(Trip())
            evidence = store.evidence_for_chunks(trip.id, store.retrieve(trip.id, "mobility"))[0]
            assert evidence.fact_type == FactType.PUBLIC_DOCUMENT
            repo.save_evidence([evidence])
            evidence_ids.append(evidence.id)
    assert len(set(evidence_ids)) == 2
    with actor_scope(Actor("alice")):
        assert repo.get_evidence(evidence_ids[0]) is not None
        assert repo.get_evidence(evidence_ids[1]) is None
