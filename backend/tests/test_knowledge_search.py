"""混合检索与权限回归；可控向量验证逻辑，真实语义效果另行测量。"""

from __future__ import annotations

from dataclasses import replace

import pytest

from app.auth import Actor
from app.errors import AppError, NotFoundError
from app.retrieval.contracts import KnowledgeQuery, PrivateDocumentInput
from app.retrieval.indexing import IndexWorker
from app.retrieval.ingestion import DocumentService
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.search import KnowledgeSearchService
from app.retrieval.vector_codec import fingerprint
from tests.test_knowledge_indexing import ControlledEncoder

OWNER = Actor("local_user")


def prepare(repo, settings):
    """两份互不重叠的资料提供有答案和无答案反例。"""
    kb = KnowledgeRepository(repo.db)
    service = DocumentService(kb)
    mobility = service.create_private(OWNER, PrivateDocumentInput(title="通行", content="轮椅使用平缓坡道", city="成都"))
    service.create_private(OWNER, PrivateDocumentInput(title="入场", content="预约登记需提前完成", city="北京"))
    encoder = ControlledEncoder()
    configured = settings.model_copy(update={"kb_profile_fingerprint": fingerprint(encoder.spec), "kb_vector_min_score": 0.8})
    return kb, service, mobility, encoder, configured


def drain(kb, settings, encoder):
    """仅执行可用合成任务，不等待或绕过失败重试策略。"""
    worker = IndexWorker(kb, settings, embedder=encoder)
    while outcome := worker.step():
        assert outcome.status == "succeeded"


def test_semantic_only_and_exact_keyword_channels_return_traceable_versions(repo, settings):
    """英文需求不与中文正文重叠，只有正确接线的向量通道才能召回。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    drain(kb, settings, encoder)
    search = KnowledgeSearchService(kb, settings, embedder=encoder)
    semantic = search.search(OWNER, KnowledgeQuery(query="mobility"))
    assert semantic.mode == "hybrid" and semantic.index_coverage == "complete"
    assert len(semantic.items) == 1 and semantic.items[0].document_id == doc.id
    assert semantic.items[0].channels == ["vector"]
    assert semantic.items[0].document_version == 1 and semantic.items[0].freshness == "unknown"
    assert doc.content[semantic.items[0].char_start:semantic.items[0].char_end] == semantic.items[0].text
    mixed = search.search(OWNER, KnowledgeQuery(query="轮椅 mobility"))
    assert set(mixed.items[0].channels) == {"keyword", "vector"}
    assert mixed.items[0].ranks == {"keyword": 1, "vector": 1}
    assert len(encoder.encoded) == 2  # 查询没有为正文补编码。


def test_no_answer_empty_query_and_uncalibrated_space_do_not_force_top_k(repo, settings):
    """无答案允许空结果；未校准的新空间不能靠取最近邻绕过相关性门槛。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    drain(kb, settings, encoder)
    search = KnowledgeSearchService(kb, settings, embedder=encoder)
    assert search.search(OWNER, KnowledgeQuery(query="quantum uncertainty")).items == []
    assert search.search(OWNER, KnowledgeQuery(query="   ")).status == "empty_query"
    uncalibrated = settings.model_copy(update={"kb_profile_fingerprint": "wrong"})
    result = KnowledgeSearchService(kb, uncalibrated, embedder=encoder).search(OWNER, KnowledgeQuery(query="mobility"))
    assert result.items == [] and result.degraded_reason == "relevance_not_calibrated"


def test_unready_index_does_not_trigger_document_embedding(repo, settings):
    """上传后 worker 未执行时仍能查新正文，但检索请求不能承担整库冷启动。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    result = KnowledgeSearchService(kb, settings, embedder=encoder).search(OWNER, KnowledgeQuery(query="轮椅"))
    assert result.mode == "keyword_only" and result.degraded_reason == "index_not_ready"
    assert result.index_coverage == "unavailable" and result.items[0].document_id == doc.id
    assert encoder.encoded == [] and encoder.query_calls == 0


def test_partial_index_reports_coverage_without_using_old_space(repo, settings):
    """部分索引只使用就绪片段；模型空间改变后旧向量完全退出该通道。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    assert IndexWorker(kb, settings, embedder=encoder).step().status == "succeeded"
    result = KnowledgeSearchService(kb, settings, embedder=encoder).search(OWNER, KnowledgeQuery(query="轮椅"))
    assert result.index_coverage == "partial" and result.degraded_reason == "index_partial"
    changed = ControlledEncoder(replace(encoder.spec, model_id="new-model"))
    mismatch = KnowledgeSearchService(kb, settings, embedder=changed).search(OWNER, KnowledgeQuery(query="轮椅"))
    assert mismatch.mode == "keyword_only" and mismatch.degraded_reason == "embedding_space_mismatch"
    assert changed.query_calls == 0


@pytest.mark.parametrize("failure", ["embedding_timeout", "embedding_auth_failed", "embedding_rate_limited"])
def test_query_provider_failure_keeps_keyword_results_and_explicit_reason(repo, settings, failure):
    """模型异常不是无答案，状态不能伪装成完整混合检索成功。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    drain(kb, settings, encoder)
    encoder.error = failure
    result = KnowledgeSearchService(kb, settings, embedder=encoder).search(OWNER, KnowledgeQuery(query="轮椅"))
    assert result.mode == "keyword_only" and result.degraded_reason == failure
    assert result.index_coverage == "complete" and result.items[0].document_id == doc.id


def test_corrupt_vector_disables_entire_vector_channel_without_zero_padding(repo, settings):
    """持久化 blob 损坏显式报契约降级，不能把损坏记录补成另一个方向。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    drain(kb, settings, encoder)
    with kb.transaction() as conn:
        conn.execute("UPDATE kb_vectors SET vector_blob=? WHERE chunk_id=?", (b"bad", doc.chunks[0].id))
    result = KnowledgeSearchService(kb, settings, embedder=encoder).search(OWNER, KnowledgeQuery(query="轮椅"))
    assert result.mode == "keyword_only" and result.degraded_reason == "embedding_contract_invalid"
    assert result.items[0].channels == ["keyword"]


def test_delete_during_query_encoding_removes_result_before_body_is_returned(repo, settings):
    """检索快照合法也不能绕过返回前的当前版本校验。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    drain(kb, settings, encoder)
    encoder.on_query = lambda: service.delete_private(OWNER, doc.id, 1)
    result = KnowledgeSearchService(kb, settings, embedder=encoder).search(OWNER, KnowledgeQuery(query="mobility"))
    assert result.items == []


def test_scope_limit_is_explicit_and_filters_are_applied_before_capacity_check(repo, settings):
    """超限不截断；城市过滤后的合法小范围仍可检索。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    settings = settings.model_copy(update={"kb_max_chunks": 1})
    search = KnowledgeSearchService(kb, settings, embedder=encoder)
    with pytest.raises(AppError) as error:
        search.search(OWNER, KnowledgeQuery(query="轮椅"))
    assert error.value.code == "knowledge_scope_too_large"
    assert search.search(OWNER, KnowledgeQuery(query="")).status == "empty_query"
    assert search.search(OWNER, KnowledgeQuery(query="轮椅", city="成都")).items[0].document_id == doc.id


def test_public_published_only_and_foreign_private_are_filtered_before_encoding(repo, settings):
    """公共发布状态与私人归属是 SQL 前置条件，不是在全局向量近邻中事后筛选。"""
    kb, service, doc, encoder, settings = prepare(repo, settings)
    foreign = service.create_private(Actor("other"), PrivateDocumentInput(title="隐私", content="privateforeignsecret 轮椅"))
    public = service.create_private(OWNER, PrivateDocumentInput(title="公共", content="轮椅坡道资料"))
    candidate = service.create_private(OWNER, PrivateDocumentInput(title="候选", content="candidateonlysecret 预约"))
    with kb.transaction() as conn:
        for item, status in ((public, "published"), (candidate, "candidate")):
            conn.execute("UPDATE kb_documents SET visibility='public',owner_id=NULL WHERE id=?", (item.id,))
            conn.execute("UPDATE kb_document_versions SET publication_status=? WHERE document_id=?", (status, item.id))
            conn.execute("UPDATE kb_jobs SET owner_id=NULL WHERE target_id=?", (item.id,))
    drain(kb, settings, encoder)
    search = KnowledgeSearchService(kb, settings, embedder=encoder)
    public_only = search.search(Actor("third"), KnowledgeQuery(query="轮椅", scope="both"))
    assert {item.document_id for item in public_only.items} == {public.id}
    assert not search.search(OWNER, KnowledgeQuery(query="privateforeignsecret")).items
    assert not search.search(OWNER, KnowledgeQuery(query="candidateonlysecret", scope="public")).items
    with pytest.raises(NotFoundError):
        search.search(OWNER, KnowledgeQuery(query="", document_id=foreign.id))


def test_global_bm25_prefers_concise_relevant_passage(repo, settings):
    """跨文档同一统计基准下，冗长背景不应仅因词项存在就和精确说明同分。"""
    kb = KnowledgeRepository(repo.db)
    service = DocumentService(kb)
    concise = service.create_private(OWNER, PrivateDocumentInput(title="预约", content="展馆预约提前完成"))
    service.create_private(OWNER, PrivateDocumentInput(title="背景", content="背景介绍" * 100 + "展馆预约提前完成"))
    encoder = ControlledEncoder()
    result = KnowledgeSearchService(kb, settings, embedder=encoder).evaluate(OWNER, KnowledgeQuery(query="展馆预约提前"), strategy="bm25")
    assert result.items[0].document_id == concise.id


def test_entity_name_without_body_support_does_not_answer_different_question(repo, settings):
    """匹配展馆名称不等于预约文档能回答退款；主题查询仍可以定位该文档。"""
    kb = KnowledgeRepository(repo.db)
    doc = DocumentService(kb).create_private(OWNER, PrivateDocumentInput(
        title="北京明远展馆预约指南", content="北京明远展馆实名登记，提前七天预约。"))
    search = KnowledgeSearchService(kb, settings, embedder=ControlledEncoder())
    assert not search.evaluate(OWNER, KnowledgeQuery(query="北京明远展馆退款多久到账"), strategy="bm25").items
    assert search.evaluate(OWNER, KnowledgeQuery(query="北京明远展馆"), strategy="bm25").items[0].document_id == doc.id
