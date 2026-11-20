"""D2 合成验收：来源、人工审核、发布切换、冲突、撤回、权限和升级备份。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone, timedelta
import sqlite3
import json

from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from app.auth import Actor, actor_scope
from app.config import Settings
from app.domain.models import Trip
from app.errors import AppError, ConflictError, InputError, NotFoundError
from app.main import create_app
from app.places.contracts import FactInput, FactUpdate, PlaceInput, PlaceUpdate
from app.places.service import PlaceService
from app.retrieval.contracts import KnowledgeQuery, PrivateDocumentInput
from app.retrieval.indexing import IndexWorker
from app.retrieval.ingestion import DocumentService
from app.retrieval.public_contracts import (
    SourcePolicyInput, SourcePolicyUpdate, PublicDocumentInput, PublicDocumentUpdate,
    ReviewInput, PublishInput, RetractInput, canonical_url,
)
from app.retrieval.public_updates import PublicUpdateService
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.search import KnowledgeSearchService
from app.storage.db import Database, Repository, SCHEMA_VERSION

ADMIN, A, B = Actor("curator", is_admin=True), Actor("alice"), Actor("bob")
TEXT = "合成展馆公开来源：成人票80元。儿童票40元。入馆需要提前实名预约。"
REASON = "管理员已对照公开原文，确认对象身份、字段值与适用条件一致。"


@pytest.fixture
def public(repo):
    """仅使用隔离库和离线编码，不访问用户资料或真实公共网站。"""
    service = PublicUpdateService(repo.db)
    service.places = PlaceService(repo.db)
    service.place = service.places.create(ADMIN, PlaceInput(name="合成展馆", city_code="510100"))
    service.policy = service.create_policy(ADMIN, SourcePolicyInput(
        institution="合成展馆管理处", url_prefix="https://example.org/place",
        place_ids=[service.place.id], allowed_fact_types=["ticket", "reservation", "opening_hours", "notice"]))
    return service


def document_body(public, **changes):
    """明确公开原文的手工候选，发布时间缺失与获取时间独立保存。"""
    data = dict(policy_id=public.policy["id"], place_id=public.place.id, title="合成票务说明", city="成都",
                source_url="https://example.org/place/tickets", content=TEXT, fetched_at=datetime.now(timezone.utc))
    data.update(changes)
    return data


def document_review(public, doc, **changes):
    """绑定明确的候选、规则和景点版本，不用模型自报置信度代替人工审核。"""
    data = dict(expected_version=doc["version"], expected_policy_version=doc["policy_version"],
                expected_place_version=doc["place_version"], decision="approve",
                checks=["source_identity", "body_permission"], rationale=REASON)
    data.update(changes)
    return public.review_document(ADMIN, doc["id"], ReviewInput(**data))


def published_document(public, **changes):
    """正式走候选—审核—发布服务，不直接 SQL 改可见性。"""
    doc = public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public, **changes)))
    review = document_review(public, doc)
    public.publish_document(ADMIN, doc["id"], PublishInput(review_id=review["review_id"], expected_version=doc["version"]))
    return public.get_candidate(ADMIN, doc["id"])


def candidate_fact(public, doc, *, amount=8000, variant="adult.day", conditions=None, dates=None):
    """完整来源区间支持精确定位，多个票种/日期共用真实发布的合成来源。"""
    data = dict(variant_key=variant, value=dict(fact_type="ticket", ticket_name=variant, amount_minor=amount, currency="CNY"),
                source=dict(document_id=doc["id"], version=doc["version"], char_start=0, char_end=len(doc["content"]), quote=doc["content"]))
    if conditions is not None:
        data["conditions"] = conditions
    if dates is not None:
        data.update(valid_from=dates[0], valid_to=dates[1])
    return public.places.create_fact(ADMIN, public.place.id, FactInput(**data))


def fact_review(public, fact, **changes):
    """人工确认值/引文/条件日期，测试中不调用模型审核。"""
    data = dict(expected_version=fact.version, expected_policy_version=public.policy["version"],
                expected_place_version=public.place.version, decision="approve",
                checks=["source_identity", "evidence_support", "conditions_dates"], rationale=REASON)
    data.update(changes)
    return public.review_fact(ADMIN, public.place.id, fact.id, ReviewInput(**data))


def publish_fact(public, fact):
    """先审核再消费批准快照发布，保留实际 conflict 返回供断言。"""
    review = fact_review(public, fact)
    return public.publish_fact(ADMIN, public.place.id, fact.id, PublishInput(review_id=review["review_id"], expected_version=fact.version))


@pytest.mark.parametrize("url", [
    "http://example.org/place", "https://user:password@example.org/place", "https://example.org:8443/place",
    "https://example.org/place/../elsewhere", "https://example.org/place/%2e%2e/elsewhere",
    "https://example.org/place%2felsewhere", "https://example.org/place/%252e%252e/elsewhere",
    "https://example.org//place", "https://example.org/place\\elsewhere", "https://example.org/place /a",
])
def test_source_url_contract_rejects_ambiguous_or_nonpublic_schemes(url):
    """来源范围审核不容许 URL 编码或路径边界歧义；此处不执行网页请求。"""
    with pytest.raises(ValueError):
        canonical_url(url)


@pytest.mark.parametrize("url", ["https://example.org.evil/place/tickets", "https://example.org/place-other/tickets", "https://evil.org/place/tickets"])
def test_source_policy_matches_exact_host_path_and_place(public, url):
    """域名允许不等于任意页面允许，路径必须落在明确的段边界内。"""
    with pytest.raises(InputError):
        public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public, source_url=url)))
    other = public.places.create(ADMIN, PlaceInput(name="同名合成展馆", city_code="310100"))
    with pytest.raises(InputError):
        public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public, place_id=other.id)))
    assert public.list_candidates(ADMIN) == []


def test_body_permission_and_disabled_policy_are_enforced_before_storage(public):
    """不允许正文的规则可登记，但正文导入拒绝，不能先保存后补检查。"""
    for changes in (dict(allow_body_storage=False), dict(enabled=False)):
        rule = SourcePolicyInput(institution="受限来源", url_prefix="https://example.org/place", place_ids=[public.place.id], **changes)
        policy = public.create_policy(ADMIN, rule)
        with pytest.raises(InputError):
            public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public, policy_id=policy["id"])))
    assert public.list_candidates(ADMIN) == []


def test_public_candidate_not_readable_indexed_or_searchable_until_published(public, settings):
    """候选不能通过普通正文、历史、引用、RAG 或 worker 提前泄露；发布后跨用户复用。"""
    doc = public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public)))
    repo = KnowledgeRepository(public.db)
    search = KnowledgeSearchService(repo, settings)
    with pytest.raises(NotFoundError):
        repo.get(A, doc["id"])
    assert search.search(A, KnowledgeQuery(query="成人票", scope="public")).items == []
    assert IndexWorker(repo, settings).step() is None
    review = document_review(public, doc)
    publish = PublishInput(review_id=review["review_id"], expected_version=1)
    assert public.publish_document(ADMIN, doc["id"], publish)["status"] == "published"
    assert repo.get(A, doc["id"]).content == repo.get(B, doc["id"]).content == TEXT
    hit = search.search(B, KnowledgeQuery(query="成人票", scope="public")).items[0]
    assert hit.document_id == doc["id"] and hit.document_version == 1
    assert hit.published_at is None and hit.last_checked_at is not None and hit.freshness == "current"
    assert hit.next_check_at is not None
    with pytest.raises(ConflictError):
        public.publish_document(ADMIN, doc["id"], publish)
    assert IndexWorker(repo, settings).step().status == "succeeded"
    assert public.history(ADMIN, "document", doc["id"])["reviews"][0]["consumed_at"] is not None


def test_url_dedup_and_noop_import_preserve_vectors_and_check_time(public, settings):
    """URL 规范化去重；重复导入既不重新编码，也不虚构新的来源核验时间。"""
    doc = published_document(public)
    worker = IndexWorker(KnowledgeRepository(public.db), settings)
    assert worker.step().status == "succeeded"
    with pytest.raises(ConflictError):
        public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public, source_url="https://EXAMPLE.org:443/place/tickets#fragment")))
    same = public.update_candidate(ADMIN, doc["id"], PublicDocumentUpdate(**document_body(public, expected_version=1)))
    assert same["unchanged"] and same["version"] == 1 and same["last_checked_at"] == doc["last_checked_at"]
    assert worker.step() is None


def test_review_checks_version_rejection_and_snapshot_replay(public):
    """审核不可省略检查项，不接受过期对象版本；被拒绝的候选不能重放先前批准。"""
    doc = public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public)))
    with pytest.raises(InputError):
        document_review(public, doc, checks=["source_identity"])
    with pytest.raises(ConflictError):
        document_review(public, doc, expected_place_version=2)
    approved = document_review(public, doc)
    rejected = document_review(public, doc, decision="reject", checks=[])
    assert rejected["decision"] == "reject"
    with pytest.raises(ConflictError):
        public.publish_document(ADMIN, doc["id"], PublishInput(review_id=approved["review_id"], expected_version=1))
    assert public.get_candidate(ADMIN, doc["id"])["state"] == "rejected"


def test_new_candidate_does_not_replace_published_source_before_review(public, settings):
    """源变更先建立新候选，发布后才切换检索，同时失效旧事实与租约。"""
    first = published_document(public)
    fact = candidate_fact(public, first)
    assert publish_fact(public, fact)["status"] == "published"
    repo = KnowledgeRepository(public.db)
    worker = IndexWorker(repo, settings)
    old_job = worker.queue.claim(worker.space)
    changed = public.update_candidate(ADMIN, first["id"], PublicDocumentUpdate(**document_body(public, expected_version=1, content="合成展馆票价调整为90元。")))
    assert changed["version"] == 2 and changed["active_version"] == 1
    assert repo.get(A, first["id"]).version == 1
    assert public.places.get_fact(ADMIN, public.place.id, fact.id).publication_status == "published"
    review = document_review(public, changed)
    public.publish_document(ADMIN, first["id"], PublishInput(review_id=review["review_id"], expected_version=2))
    assert repo.get(A, first["id"]).version == 2
    assert not repo.reference_available(A, first["id"], 1)
    assert public.places.get_fact(ADMIN, public.place.id, fact.id).publication_status == "needs_review"
    with repo.db.connect() as conn:
        assert not repo.index_write_allowed(conn, old_job.id, old_job.token, datetime.now(timezone.utc).isoformat())
    with pytest.raises(ConflictError):
        fact_review(public, fact)
    with pytest.raises(NotFoundError):
        repo.get(A, first["id"], 1)


def test_candidate_cas_and_approval_becomes_stale_after_edit(public):
    """并发候选编辑仅成功一次，审核旧候选不能发布新正文或复活旧版本。"""
    first = public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public)))
    approved = document_review(public, first)
    update = PublicDocumentUpdate(**document_body(public, expected_version=1, content="合成新正文"))
    def edit():
        """两个请求使用同一个预期候选版本，以检验数据库写锁及 CAS。"""
        try:
            return public.update_candidate(ADMIN, first["id"], update)["version"]
        except ConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: edit(), range(2)))
    assert sorted(map(str, results)) == ["2", "conflict"]
    for version in (1, 2):
        with pytest.raises(ConflictError):
            public.publish_document(ADMIN, first["id"], PublishInput(review_id=approved["review_id"], expected_version=version))


def test_document_retract_invalidates_evidence_and_running_index(public, repo, store, settings):
    """撤回后旧证据正文不再回灌，旧索引租约不能写回；历史审核仍可追溯。"""
    doc = published_document(public)
    with actor_scope(A):
        trip = repo.create_trip(Trip())
        evidence = store.evidence_for_chunks(trip.id, store.retrieve(trip.id, "成人票"))[0]
        repo.save_evidence([evidence])
    worker = IndexWorker(KnowledgeRepository(public.db), settings)
    job = worker.queue.claim(worker.space)
    public.retract_document(ADMIN, doc["id"], RetractInput(expected_version=1, reason=REASON))
    with actor_scope(A):
        safe = repo.get_evidence(evidence.id)
        assert "80元" not in str(safe.payload) and safe.payload["source_unavailable"]
        assert store.retrieve(trip.id, "成人票") == []
    with public.db.connect() as conn:
        assert not worker.repo.index_write_allowed(conn, job.id, job.token, datetime.now(timezone.utc).isoformat())
    assert worker.queue.reconcile(worker.space) == 0
    assert public.get_candidate(ADMIN, doc["id"], 1)["content"] == TEXT
    assert public.history(ADMIN, "document", doc["id"])["events"][-1]["action"] == "retracted"


@pytest.mark.parametrize("change", ["policy", "place"])
def test_rule_or_identity_change_invalidates_published_and_pending_reviews(public, change):
    """规则/对象版本变化同步撤回内容，旧批准不能继续发布，必须新建审核快照。"""
    doc = published_document(public)
    fact = candidate_fact(public, doc)
    publish_fact(public, fact)
    pending = public.update_candidate(ADMIN, doc["id"], PublicDocumentUpdate(**document_body(public, expected_version=1, content="待审新原文。")))
    approval = document_review(public, pending)
    if change == "policy":
        rule = public.policy["rule"].model_dump()
        public.update_policy(ADMIN, public.policy["id"], SourcePolicyUpdate(**rule, expected_version=1))
    else:
        public.places.update(ADMIN, public.place.id, PlaceUpdate(name="合成新对象名", city_code="510100", expected_version=1))
    with pytest.raises(NotFoundError):
        KnowledgeRepository(public.db).get(A, doc["id"])
    assert public.places.get_fact(ADMIN, public.place.id, fact.id).publication_status == "needs_review"
    with pytest.raises(ConflictError):
        public.publish_document(ADMIN, doc["id"], PublishInput(review_id=approval["review_id"], expected_version=2))


def test_fact_review_requires_current_published_correct_place_and_field(public):
    """公共文档允许参考，不代表它有结构化票价发布权限或能证明其他同名景点。"""
    draft = public.create_candidate(ADMIN, PublicDocumentInput(**document_body(public)))
    fact = candidate_fact(public, draft)
    with pytest.raises(ConflictError):
        fact_review(public, fact)
    review = document_review(public, draft)
    public.publish_document(ADMIN, draft["id"], PublishInput(review_id=review["review_id"], expected_version=1))
    with pytest.raises(InputError):
        fact_review(public, fact, checks=["source_identity"])
    public.update_policy(ADMIN, public.policy["id"], SourcePolicyUpdate(**{
        **public.policy["rule"].model_dump(), "allowed_fact_types": []}, expected_version=1))
    next_doc = public.update_candidate(ADMIN, draft["id"], PublicDocumentUpdate(**document_body(public, expected_version=1)))
    review = document_review(public, next_doc)
    public.publish_document(ADMIN, draft["id"], PublishInput(review_id=review["review_id"], expected_version=2))
    newer = candidate_fact(public, next_doc)
    with pytest.raises(InputError):
        fact_review(public, newer, expected_policy_version=2)
    other = public.places.create(ADMIN, PlaceInput(name="同名馆", city_code="310100"))
    wrong = public.places.create_fact(ADMIN, other.id, FactInput.model_validate(newer.model_dump(include=set(FactInput.model_fields))))
    with pytest.raises(InputError):
        public.review_fact(ADMIN, other.id, wrong.id, ReviewInput(expected_version=1, expected_policy_version=2,
            expected_place_version=1, decision="approve", checks=["source_identity", "evidence_support", "conditions_dates"], rationale=REASON))


def test_conflicts_persist_both_sides_and_need_explicit_retract_and_new_review(public):
    """冲突不被事务回滚抹掉，第三条事实不能趁双方已标冲突时绕过检查。"""
    doc = published_document(public)
    first, second, third = (candidate_fact(public, doc, amount=amount) for amount in (8000, 9000, 10000))
    assert publish_fact(public, first)["status"] == "published"
    result = publish_fact(public, second)
    assert result["status"] == "conflict" and len(result["conflict_ids"]) == 1
    assert public.places.get_fact(ADMIN, public.place.id, first.id).publication_status == "conflicted"
    assert publish_fact(public, third)["status"] == "conflict"
    public.retract_fact(ADMIN, public.place.id, second.id, RetractInput(expected_version=1, reason=REASON))
    public.retract_fact(ADMIN, public.place.id, third.id, RetractInput(expected_version=1, reason=REASON))
    assert public.places.get_fact(ADMIN, public.place.id, first.id).publication_status == "conflicted"
    assert publish_fact(public, first)["status"] == "published"
    state = public.publication_state(ADMIN, public.place.id, first.id)
    assert all(row["status"] == "resolved" for row in state["conflicts"])


@pytest.mark.parametrize("difference", ["variant", "dates", "age"])
def test_different_ticket_types_dates_and_proven_disjoint_conditions_can_coexist(public, difference):
    """日期区间端点包含；只有明确互斥的数值条件才避免误判冲突。"""
    doc = published_document(public)
    kwargs_first, kwargs_second = {}, {}
    if difference == "variant":
        kwargs_second = dict(variant="child.day")
    elif difference == "dates":
        kwargs_first, kwargs_second = dict(dates=("2026-10-01", "2026-10-31")), dict(dates=("2026-11-01", "2026-11-30"))
    else:
        kwargs_first, kwargs_second = dict(conditions={"max_age": 12}), dict(conditions={"min_age": 13})
    first = candidate_fact(public, doc, amount=8000, **kwargs_first)
    second = candidate_fact(public, doc, amount=4000, **kwargs_second)
    assert publish_fact(public, first)["status"] == "published"
    assert publish_fact(public, second)["status"] == "published"


def test_latest_rejected_fact_review_cannot_replay_old_approval(public):
    """同一事实后来的拒绝优先于旧批准，审核结论不能选择性重放。"""
    doc = published_document(public)
    fact = candidate_fact(public, doc)
    approved = fact_review(public, fact)
    fact_review(public, fact, decision="reject", checks=[])
    with pytest.raises(ConflictError):
        public.publish_fact(ADMIN, public.place.id, fact.id, PublishInput(review_id=approved["review_id"], expected_version=1))


def test_stale_source_needs_new_observation_and_review(public, settings):
    """过期原文不能靠点批准变新鲜；重新读取相同正文仍需要新审核且可复用编码。"""
    doc = published_document(public)
    worker = IndexWorker(KnowledgeRepository(public.db), settings)
    assert worker.step().status == "succeeded"
    with public.db.connect() as conn:
        conn.execute("UPDATE kb_document_versions SET next_check_at=? WHERE document_id=?", ((datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(), doc["id"]))
    hit = KnowledgeSearchService(KnowledgeRepository(public.db), settings).search(A, KnowledgeQuery(query="成人票")).items[0]
    assert hit.freshness == "stale" and hit.published_at is None
    fact = candidate_fact(public, doc)
    with pytest.raises(InputError):
        fact_review(public, fact)
    checked = public.update_candidate(ADMIN, doc["id"], PublicDocumentUpdate(**document_body(public, expected_version=1)))
    assert checked["version"] == 2
    review = document_review(public, checked)
    public.publish_document(ADMIN, doc["id"], PublishInput(review_id=review["review_id"], expected_version=2))
    outcome = worker.step()
    assert outcome.status == "succeeded" and outcome.encoded_chunks == 0 and outcome.reused_chunks > 0


def test_private_resources_never_enter_public_service_or_dedup(public):
    """私有 URL 与公开 URL 去重独立；不能把私人 ID 当公共编辑/审核/发布入口。"""
    private = DocumentService(KnowledgeRepository(public.db)).create_private(A, PrivateDocumentInput(
        title="私密", content=TEXT, source_url="https://example.org/place/tickets"))
    doc = published_document(public)
    assert doc["id"] != private.id
    for action in (
        lambda: public.get_candidate(ADMIN, private.id),
        lambda: public.update_candidate(ADMIN, private.id, PublicDocumentUpdate(**document_body(public, expected_version=1))),
        lambda: public.retract_document(ADMIN, private.id, RetractInput(expected_version=1, reason=REASON)),
    ):
        with pytest.raises(NotFoundError):
            action()
    assert KnowledgeRepository(public.db).get(A, private.id).visibility == "private"


def test_public_http_management_denies_user_and_model_authority_parameters(tmp_path):
    """端到端仅可信管理员会话能发布，工作区头和正文批准字段均无效。"""
    def resolver(request):
        """测试固定会话，真实部署仍由宿主验签与撤销检查。"""
        actor = {"admin": ADMIN, "user": A}.get(request.headers.get("Authorization"))
        if actor is None:
            raise AppError("请先登录", code="unauthenticated", status_code=401)
        return actor
    app = create_app(Settings(_env_file=None, data_dir=tmp_path, offline_demo=True, auth_mode="external"), actor_resolver=resolver)
    admin, user = {"Authorization": "admin"}, {"Authorization": "user", "X-Workspace-Id": "curator"}
    with TestClient(app) as client:
        place = client.post("/api/admin/places", headers=admin, json=dict(name="合成馆", city_code="510100")).json()
        base = "/api/admin/knowledge"
        policy_data = dict(institution="合成机构", url_prefix="https://example.org/place", place_ids=[place["id"]], allowed_fact_types=["ticket"])
        assert client.post(base + "/source-policies", headers=user, json=policy_data).status_code == 403
        policy = client.post(base + "/source-policies", headers=admin, json=policy_data).json()
        data = dict(policy_id=policy["id"], place_id=place["id"], source_url="https://example.org/place/tickets",
                    title="公开原文", content=TEXT, fetched_at=datetime.now(timezone.utc).isoformat())
        assert client.post(base + "/documents", headers=user, json=data).status_code == 403
        assert client.post(base + "/documents", headers=admin, json={**data, "visibility": "public"}).status_code == 422
        doc = client.post(base + "/documents", headers=admin, json=data).json()
        path = base + "/documents/" + doc["id"]
        assert client.get(path, headers=user).status_code == 403
        assert client.get(base + "/documents", headers=user).status_code == 403
        assert client.get(f"/api/knowledge/documents/{doc['id']}", headers=user).status_code == 404
        review_data = dict(expected_version=1, expected_policy_version=1, expected_place_version=1, decision="approve",
                           checks=["source_identity", "body_permission"], rationale=REASON)
        assert client.post(path + "/reviews", headers=user, json=review_data).status_code == 403
        review = client.post(path + "/reviews", headers=admin, json=review_data).json()
        pub = dict(review_id=review["review_id"], expected_version=1)
        assert client.post(path + "/publish", headers=user, json=pub).status_code == 403
        assert client.post(path + "/publish", headers=admin, json={**pub, "approved": True}).status_code == 422
        assert client.post(path + "/publish", headers=admin, json=pub).json()["status"] == "published"
        assert client.get(f"/api/knowledge/documents/{doc['id']}", headers=user).status_code == 200
        fact_path = f"/api/admin/places/{place['id']}/facts"
        fact = client.post(fact_path, headers=admin, json=dict(variant_key="adult", value=dict(
            fact_type="ticket", ticket_name="成人票", amount_minor=8000, currency="CNY"), source=dict(
            document_id=doc["id"], version=1, char_start=0, char_end=len(TEXT), quote=TEXT))).json()
        fact_path += "/" + fact["id"]
        fact_checks = {**review_data, "checks": ["source_identity", "evidence_support", "conditions_dates"]}
        assert client.post(fact_path + "/reviews", headers=user, json=fact_checks).status_code == 403
        fact_reviewed = client.post(fact_path + "/reviews", headers=admin, json=fact_checks).json()
        fact_publish = dict(review_id=fact_reviewed["review_id"], expected_version=1)
        assert client.post(fact_path + "/publish", headers=user, json=fact_publish).status_code == 403
        assert client.post(fact_path + "/publish", headers=admin, json=fact_publish).json()["status"] == "published"
        assert client.get(fact_path + "/publication", headers=admin).json()["publications"][0]["status"] == "published"
        assert client.get(fact_path + "/publication", headers=user).status_code == 403
        assert client.get(fact_path + "/history", headers=user).status_code == 403
        assert client.post(fact_path + "/retract", headers=user, json=dict(expected_version=1, reason=REASON)).status_code == 403
        assert client.post(fact_path + "/retract", headers=admin, json=dict(expected_version=1, reason=REASON)).status_code == 200
        assert client.post(path + "/retract", headers=user, json=dict(expected_version=1, reason=REASON)).status_code == 403
        assert client.get(path + "/history", headers=user).status_code == 403
        assert client.post(path + "/retract", headers=admin, json=dict(expected_version=1, reason=REASON)).status_code == 200
        assert client.get(f"/api/knowledge/documents/{doc['id']}", headers=user).status_code == 404


@pytest.mark.parametrize("field,value", [("fetched_at", "2026-10-01T12:00:00"), ("fetched_at", "2099-01-01T00:00:00+00:00"), ("owner_id", "alice"), ("private_document_id", "secret")])
def test_public_input_rejects_unknown_authority_and_bad_observation_times(public, field, value):
    """不接受私人副本指针、所有者或无时区/未来时间，避免伪造来源检查时效。"""
    with pytest.raises(ValidationError):
        PublicDocumentInput(**{**document_body(public), field: value})


def test_v4_upgrade_preserves_d1_facts_and_private_sources(tmp_path):
    """结构 4 升级到 5 保留候选事实、正文与原文约束，升级前生成一致快照。"""
    path = tmp_path / "v4.sqlite"
    db = Database(path)
    places = PlaceService(db)
    place = places.create(ADMIN, PlaceInput(name="旧合成馆", city_code="510100"))
    private = DocumentService(KnowledgeRepository(db)).create_private(A, PrivateDocumentInput(title="已有私人", content=TEXT))
    source_service = PublicUpdateService(db)
    rule = source_service.create_policy(ADMIN, SourcePolicyInput(institution="旧公开来源", url_prefix="https://example.org/place", place_ids=[place.id]))
    source = source_service.create_candidate(ADMIN, PublicDocumentInput(policy_id=rule["id"], place_id=place.id,
        title="已有公开原文", source_url="https://example.org/place/old", content=TEXT, fetched_at=datetime.now(timezone.utc)))
    fact = places.create_fact(ADMIN, place.id, FactInput(variant_key="adult", value=dict(fact_type="ticket", ticket_name="成人票", amount_minor=8000, currency="CNY"),
        source=dict(document_id=source["id"], version=1, char_start=0, char_end=len(TEXT), quote=TEXT)))
    with db.connect() as conn:
        for table in ("kb_public_events", "place_fact_conflicts", "place_fact_publications", "kb_public_reviews",
                      "kb_public_candidates", "kb_public_sources", "kb_source_policy_versions", "kb_source_policies"):
            conn.execute(f"DROP TABLE {table}")  # 本用例固定表名，无外部输入。
        conn.execute("PRAGMA user_version=4")
    upgraded = Database(path)
    assert PlaceService(upgraded).get(A, place.id).name == "旧合成馆"
    assert KnowledgeRepository(upgraded).get(A, private.id).content == TEXT
    retained = PlaceService(upgraded).get_fact(ADMIN, place.id, fact.id)
    assert retained.value.amount_minor == 8000 and retained.source.quote == TEXT
    backups = list(tmp_path.glob(f"*.pre-kb-v{SCHEMA_VERSION}.*.bak"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 4
        assert conn.execute("SELECT name FROM places WHERE id=?", (place.id,)).fetchone()[0] == "旧合成馆"


def test_review_basis_preserves_identity_before_later_edit(public):
    """身份历史没有独立表时，审核记录必须保存当时对象快照，不能只剩不可解释的哈希。"""
    doc = published_document(public)
    public.places.update(ADMIN, public.place.id, PlaceUpdate(name="修改后的展馆", city_code="510100", expected_version=1))
    review = public.history(ADMIN, "document", doc["id"])["reviews"][0]
    basis = json.loads(review["snapshot_json"])
    assert basis["place"]["name"] == "合成展馆" and basis["place"]["version"] == 1
    assert basis["policy"]["institution"] == "合成展馆管理处"
    assert basis["content_hash"] == doc["content_hash"]


def test_actual_worker_cannot_write_after_retract_during_encoding(public, settings):
    """外部编码期间撤回来源，返回向量也必须丢弃，不能复活已撤回内容。"""
    doc = published_document(public)
    worker = IndexWorker(KnowledgeRepository(public.db), settings)
    delegate = worker.embedder
    class RetractingEmbedder:
        """只替换网络边界，其他索引领取、写回事务全部运行真实代码。"""
        spec = delegate.spec

        def embed_many(self, texts):
            """模拟网络请求尚未返回时管理员撤回来源。"""
            public.retract_document(ADMIN, doc["id"], RetractInput(expected_version=1, reason=REASON))
            return [delegate.embed(text) for text in texts]
    worker.embedder = RetractingEmbedder()
    assert worker.step().status == "lease_lost"
    with public.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM kb_vectors").fetchone()[0] == 0


def test_fact_edit_keeps_approved_version_until_replacement_is_reviewed(public):
    """编辑产生新候选，旧发布不冒充新版本；新批准后旧版本退出而不是静默被覆盖。"""
    doc = published_document(public)
    fact = candidate_fact(public, doc)
    publish_fact(public, fact)
    body = FactInput.model_validate(fact.model_dump(include=set(FactInput.model_fields))).model_dump()
    body["value"]["amount_minor"] = 9000
    updated = public.places.update_fact(ADMIN, public.place.id, fact.id, FactUpdate(**body, expected_version=1))
    assert updated.version == 2 and updated.publication_status == "unreviewed"
    assert public.publication_state(ADMIN, public.place.id, fact.id)["publications"][0]["status"] == "published"
    assert publish_fact(public, updated)["status"] == "published"
    assert [item["status"] for item in public.publication_state(ADMIN, public.place.id, fact.id)["publications"]] == ["superseded", "published"]


def test_shared_date_endpoint_is_a_conflict(public):
    """有效期两端包含，10 月 31 日被两条不同票价覆盖必须作为冲突保留。"""
    doc = published_document(public)
    first = candidate_fact(public, doc, dates=("2026-10-01", "2026-10-31"))
    second = candidate_fact(public, doc, amount=9000, dates=("2026-10-31", "2026-11-30"))
    assert publish_fact(public, first)["status"] == "published"
    assert publish_fact(public, second)["status"] == "conflict"


def test_publish_failure_rolls_back_pointer_fact_invalidation_and_review_consumption(public, monkeypatch):
    """故意在索引意图落库时失败，证明公开指针、相关事实和审核消费不会部分提交。"""
    first = published_document(public)
    fact = candidate_fact(public, first)
    publish_fact(public, fact)
    changed = public.update_candidate(ADMIN, first["id"], PublicDocumentUpdate(**document_body(public, expected_version=1, content="合成更新后正文。")))
    approval = document_review(public, changed)
    def fail_enqueue(*args):
        """模拟最后一个落库步骤失败，之前的状态变更必须全部回滚。"""
        raise RuntimeError("synthetic transaction failure")
    monkeypatch.setattr("app.retrieval.public_updates.enqueue_index", fail_enqueue)
    with pytest.raises(RuntimeError):
        public.publish_document(ADMIN, first["id"], PublishInput(review_id=approval["review_id"], expected_version=2))
    assert KnowledgeRepository(public.db).get(A, first["id"]).version == 1
    assert public.places.get_fact(ADMIN, public.place.id, fact.id).publication_status == "published"
    assert public.get_candidate(ADMIN, first["id"])["state"] == "candidate"
    history = public.history(ADMIN, "document", first["id"])
    assert next(row for row in history["reviews"] if row["id"] == approval["review_id"])["consumed_at"] is None
