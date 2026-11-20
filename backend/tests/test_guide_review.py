from __future__ import annotations

from app.domain.models import FactType
from app.tools.fixtures import DEMO_GUIDE
from tests.helpers import FULL_REQ, create_trip, planned_trip


def test_guide_review_flags_windows_reservation_and_staleness(service, guide_service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    doc = service.add_document(
        trip_id,
        title="三天杭州景点排满",
        content=DEMO_GUIDE,
        published_at=__import__("datetime").date(2024, 1, 1),
    )
    review = guide_service.review(trip_id, doc["id"])
    assert review.document_id == doc["id"]
    assert review.mode == "offline_rule"
    assert review.stale_warning
    texts = " ".join(item.text for item in review.problems)
    # 攻略按 09:00 起算，但当天实际可游玩窗口从到达酒店后才开始（含出站与接驳）。
    assert "14:25" in texts
    assert "11:50" in texts
    assert "无需预约" in texts or "预约" in texts
    assert "周一" in texts or "闭馆" in texts
    assert review.citations
    assert any("《" in citation for citation in review.citations)


def test_ticket_claim_conflict_is_reported(service, guide_service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    doc = service.add_document(
        trip_id,
        title="错误票价攻略",
        content="Day 1\n15:00 灵隐寺，免费，玩 2 小时。",
        published_at=__import__("datetime").date(2026, 1, 1),
    )
    review = guide_service.review(trip_id, doc["id"])
    joined = " ".join(item.text for item in review.problems)
    assert "免费" in joined and "75" in joined


def test_long_guide_is_chunked_and_cited(service, guide_service, store):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    long_content = ("杭州旅游攻略背景资料。" * 120) + "\n\n" + DEMO_GUIDE
    doc = store.add_document(
        trip_id,
        title="长攻略",
        content=long_content,
        published_at=None,
    )
    assert doc.chunk_count > 1
    chunks = store.retrieve(trip_id, "灵隐寺 西湖", document_id=doc.id)
    assert chunks
    assert all(chunk.citation for chunk in chunks)
    assert any("灵隐寺" in chunk.text for chunk in chunks)
    evidence = store.evidence_for_chunks(trip_id, chunks, query="灵隐寺")
    assert evidence
    assert all(ev.fact_type == FactType.USER_DOCUMENT for ev in evidence)
    review = guide_service.review(trip_id, doc.id)
    assert review.citations
    assert review.stale_warning  # 缺发布日期，时效降低


def test_short_guide_full_text_and_no_match(service, store):
    created = create_trip(service, {})
    trip_id = created["trip"]["id"]
    short = store.add_document(trip_id, title="短攻略", content="第一天去西湖，晚上河坊街。")
    # 全文阅读有独立入口；无关问题不能因为文档短而被伪装成检索命中。
    assert store.retrieve(trip_id, "量子计算", document_id=short.id) == []
    chunks = store.read_document(trip_id, short.id)
    assert len(chunks) == 1
    assert "西湖" in chunks[0].text

    long = store.add_document(trip_id, title="长文档", content="西湖旅游介绍。" * 300)
    assert store.retrieve(trip_id, "zzzz", document_id=long.id) == []


def test_documents_are_isolated_per_trip(service, store):
    first = create_trip(service, {})["trip"]["id"]
    second = create_trip(service, {})["trip"]["id"]
    store.add_document(second, title="第二趟的资料", content="灵隐寺预约与路线，灵隐寺。")
    assert store.retrieve(first, "灵隐寺") == []
    assert store.retrieve(second, "灵隐寺")
