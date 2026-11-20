"""D1 验收：景点身份、候选事实类型/来源/历史/日期与 HTTP 管理权限。"""

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from hashlib import sha256
import sqlite3

from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from app.auth import Actor
from app.config import Settings
from app.errors import AppError, ConflictError, InputError, NotFoundError
from app.main import create_app
from app.places.contracts import FactInput, FactUpdate, PlaceInput, PlaceUpdate
from app.places.service import PlaceService
from app.retrieval.contracts import KnowledgeQuery, PrivateDocumentInput
from app.retrieval.ingestion import DocumentService
from app.retrieval.repository import KnowledgeRepository
from app.retrieval.schema import utc_now
from app.retrieval.search import KnowledgeSearchService
from app.storage.db import Database, SCHEMA_VERSION

ADMIN = Actor("curator", is_admin=True)
USER = Actor("alice")
TEXT = "合成景点说明：成人日间票 80 元，儿童票金额未提供。临时公告另见来源。"


def public_source(db, *, version=1, content=TEXT, status="candidate"):
    """仅在隔离测试库插入公开候选，D1 不提供生产采集或发布旁路。"""
    now = utc_now()
    with db.connect() as conn:
        conn.execute("""INSERT OR IGNORE INTO kb_documents
                     (id,visibility,title,kind,source_kind,source_url,active_version,status,created_at,updated_at)
                     VALUES('public-source','public','合成公开原文','notice','fixture','https://example.org/source',1,'active',?,?)""", (now, now))
        conn.execute("""INSERT INTO kb_document_versions(document_id,version,content,content_hash,metadata_json,
                      publication_status,index_status) VALUES('public-source',?,?,?,?,?,'pending')""",
                     (version, content, sha256(content.encode()).hexdigest(), "{}", status))


def fact_body(**changes):
    """测试事实均使用明确的合成文本，不把真实票价写入业务数据库。"""
    body = dict(variant_key="adult.day", value=dict(fact_type="ticket", ticket_name="成人日间票", amount_minor=8000, currency="CNY"),
                valid_from="2026-10-01", valid_to="2026-10-31",
                source=dict(document_id="public-source", version=1, char_start=0, char_end=len(TEXT), quote=TEXT))
    body.update(changes)
    return body


@pytest.fixture
def places(repo):
    """所有用例使用 pytest 提供的临时数据库，不调用网络模型。"""
    public_source(repo.db)
    return PlaceService(repo.db)


def make_place(places, **changes):
    """合成身份保持城市可变，验证系统没有单一目的地限制。"""
    body = dict(name="人民公园", city_code="510100", aliases=["合成公园"])
    body.update(changes)
    return places.create(ADMIN, PlaceInput(**body))


def test_same_name_across_and_within_cities_never_auto_merges(places):
    """同名跨城和同城不同地址均独立；别名只返回候选而不选择唯一答案。"""
    first = make_place(places, address="东门路1号")
    second = make_place(places, city_code="310100")
    third = make_place(places, address="西门路2号")
    assert len({first.id, second.id, third.id}) == 3
    assert {x.id for x in places.find(USER, city_code="510100", name="人民公园")} == {first.id, third.id}
    assert [x.id for x in places.find(USER, city_code="310100", name="合成公园")] == [second.id]


def test_provider_namespace_uniqueness_and_conflict_rolls_back(places):
    """相同平台 ID 阻止误建，跨平台允许同值；失败更新不能清空旧绑定。"""
    first = make_place(places, provider_ids=[dict(provider="amap", external_id="p1")])
    second = make_place(places, provider_ids=[dict(provider="other", external_id="p1")])
    with pytest.raises(ConflictError):
        make_place(places, provider_ids=[dict(provider="amap", external_id="p1")])
    with pytest.raises(ConflictError):
        places.update(ADMIN, second.id, PlaceUpdate(name="错误替换", city_code="310100", expected_version=1,
                                                  provider_ids=[dict(provider="amap", external_id="p1")]))
    old = places.get(USER, second.id)
    assert old.version == 1 and old.name == "人民公园"
    assert old.provider_ids[0].provider == "other"
    assert places.find(USER, city_code="510100", provider="amap", external_id="p1")[0].id == first.id
    assert len(places.find(USER, city_code="510100")) == 2


def test_identity_optimistic_lock_and_coordinate_system(places):
    """身份修改显式版本与坐标系，过期编辑不能覆盖新版本。"""
    place = make_place(places)
    update = PlaceUpdate(name="合成公园新名", city_code="510100", expected_version=1,
                         coordinates=dict(latitude=30.2, longitude=104.2, coordinate_system="GCJ02"))
    assert places.update(ADMIN, place.id, update).version == 2
    with pytest.raises(ConflictError):
        places.update(ADMIN, place.id, update)
    with pytest.raises(ValidationError):
        PlaceInput(name="坐标缺系统", city_code="510100", coordinates=dict(latitude=30, longitude=104))


@pytest.mark.parametrize("changes", [
    dict(value=dict(fact_type="ticket", ticket_name="票", amount_minor=-1, currency="CNY")),
    dict(value=dict(fact_type="ticket", ticket_name="票", amount_minor=12.5, currency="CNY")),
    dict(value=dict(fact_type="ticket", ticket_name="票", amount_minor=True, currency="CNY")),
    dict(value=dict(fact_type="ticket", ticket_name="票", amount_minor="8000", currency="CNY")),
    dict(value=dict(fact_type="ticket", ticket_name="票", currency="JPY")),
    dict(value=dict(fact_type="ticket", ticket_name="票", currency="CNY", arbitrary="anything")),
    dict(value=dict(fact_type="unknown", text="未知字段")),
    dict(valid_from="2026-11-01", valid_to="2026-10-01"),
    dict(conditions=dict(min_age=18, max_age=12)),
    dict(conditions=dict(min_height_cm=150, max_height_cm=120)),
    dict(status="published"), dict(is_admin=True), dict(usable_for_planning=True),
    dict(source=dict(document_id="public-source", version=1, char_start=0, char_end=1, quote=TEXT)),
    dict(value=dict(fact_type="reservation", required=True, min_advance_days=7, max_advance_days=3, instructions="预约")),
])
def test_fact_contract_rejects_ambiguous_or_authority_inputs(changes):
    """类型、单位、时间、条件和权限参数都不能被任意 JSON 绕过。"""
    with pytest.raises(ValidationError):
        FactInput(**fact_body(**changes))


def test_opening_schedule_supports_closed_days_exceptions_and_overnight():
    """同一份安排支持跨午夜和特殊日期，保存本地时区且不把缺少星期推断为关闭。"""
    body = fact_body(value=dict(fact_type="opening_hours", timezone="Asia/Shanghai",
                               weekly=[dict(weekdays=[1], closed=True),
                                       dict(weekdays=[2, 3], slots=[dict(start="20:00", end="02:00", end_day_offset=1)])],
                               exceptions=[dict(date="2026-10-20", closed=True)]))
    value = FactInput(**body).value
    assert value.weekly[1].slots[0].bounds() == (1200, 1560)
    assert value.exceptions[0].date == date(2026, 10, 20)


@pytest.mark.parametrize("value", [
    dict(timezone="bad/timezone", weekly=[dict(weekdays=[1], closed=True)]),
    dict(timezone="Asia/Shanghai", weekly=[]),
    dict(timezone="Asia/Shanghai", weekly=[dict(weekdays=[1, 1], closed=True)]),
    dict(timezone="Asia/Shanghai", weekly=[dict(weekdays=[1], slots=[])]),
    dict(timezone="Asia/Shanghai", weekly=[dict(weekdays=[1], closed=True, slots=[dict(start="09:00", end="10:00")])]),
    dict(timezone="Asia/Shanghai", weekly=[dict(weekdays=[2], slots=[dict(start="22:00", end="02:00")])]),
    dict(timezone="Asia/Shanghai", weekly=[dict(weekdays=[2], slots=[dict(start="09:00", end="11:00"), dict(start="10:00", end="12:00")])]),
    dict(timezone="Asia/Shanghai", exceptions=[dict(date="2026-11-01", closed=True)]),
])
def test_opening_schedule_rejects_contradictions(value):
    """拒绝错误时区、重复星期、矛盾状态、反向和重叠时段及区间外例外。"""
    with pytest.raises(ValidationError):
        FactInput(**fact_body(value=dict(fact_type="opening_hours", **value)))


def test_tickets_variants_dates_unknown_and_free_are_distinct(places):
    """成人、儿童、夜间票及节假日规则可并存，未知价格与明确零元保持区分。"""
    place = make_place(places)
    for variant, amount, start, end in (
        ("adult.day", 8000, "2026-10-01", "2026-10-31"),
        ("child.day", None, "2026-10-01", "2026-10-31"),
        ("infant.day", 0, "2026-10-01", "2026-10-31"),
        ("adult.night", 12000, "2026-10-01", "2026-10-31"),
        ("adult.day", 10000, "2026-11-01", "2026-11-07"),
    ):
        places.create_fact(ADMIN, place.id, FactInput(**fact_body(variant_key=variant, valid_from=start, valid_to=end,
                          value=dict(fact_type="ticket", ticket_name=variant, amount_minor=amount, currency="CNY"))))
    rows = places.list_facts(ADMIN, place.id, visit_date=date(2026, 10, 31), fact_type="ticket")
    assert len(rows) == 5 and all(not row.usable_for_planning for row in rows)
    assert sum(row.date_applicability == "within_declared_range" for row in rows) == 4
    assert next(row for row in rows if row.variant_key == "child.day").value.amount_minor is None
    assert next(row for row in rows if row.variant_key == "infant.day").value.amount_minor == 0
    unknown = places.create_fact(ADMIN, place.id, FactInput(**fact_body(valid_from=None, valid_to=None)))
    assert next(row for row in places.list_facts(ADMIN, place.id, visit_date=date(2026, 10, 1))
                if row.id == unknown.id).date_applicability == "unspecified"


def test_private_quarantined_and_incorrect_sources_cannot_support_public_candidates(places):
    """管理员也不能将私人攻略作为公共依据；错误引用的失败不留下半条事实。"""
    doc = DocumentService(KnowledgeRepository(places.db)).create_private(USER, PrivateDocumentInput(title="私密", content=TEXT))
    place = make_place(places)
    for source in (
        dict(document_id=doc.id, version=1, char_start=0, char_end=len(TEXT), quote=TEXT),
        dict(document_id="public-source", version=2, char_start=0, char_end=len(TEXT), quote=TEXT),
        dict(document_id="public-source", version=1, char_start=1, char_end=len(TEXT) + 1, quote=TEXT),
        dict(document_id="public-source", version=1, char_start=0, char_end=len(TEXT), quote="错" * len(TEXT)),
    ):
        with pytest.raises(InputError):
            places.create_fact(ADMIN, place.id, FactInput(**fact_body(source=source)))
    with places.db.connect() as conn:
        conn.execute("UPDATE kb_document_versions SET publication_status='quarantined' WHERE document_id='public-source'")
    with pytest.raises(InputError):
        places.create_fact(ADMIN, place.id, FactInput(**fact_body()))
    assert places.list_facts(ADMIN, place.id) == []


def test_fact_history_is_immutable_and_versions_keep_original_source(places):
    """来源更新后候选指向新来源版本，历史仍能逐字定位旧原文且不自动重验证。"""
    place = make_place(places)
    first = places.create_fact(ADMIN, place.id, FactInput(**fact_body()))
    new_text = "合成成人日间票调整为90元。"
    public_source(places.db, version=2, content=new_text)
    update = FactUpdate(**fact_body(expected_version=1,
        value=dict(fact_type="ticket", ticket_name="成人日间票", amount_minor=9000, currency="CNY"),
        source=dict(document_id="public-source", version=2, char_start=0, char_end=len(new_text), quote=new_text)))
    assert places.update_fact(ADMIN, place.id, first.id, update).version == 2
    with pytest.raises(ConflictError):
        places.update_fact(ADMIN, place.id, first.id, update)
    history = places.get_fact(ADMIN, place.id, first.id, 1)
    assert history.value.amount_minor == 8000 and history.source.quote == TEXT
    assert history.active_version == 2 and history.source.version == 1
    assert history.created_by == ADMIN.user_id and history.status == "candidate"
    assert not history.usable_for_planning
    with pytest.raises(sqlite3.IntegrityError):
        with places.db.connect() as conn:
            conn.execute("DELETE FROM kb_document_versions WHERE document_id='public-source' AND version=1")


def test_fact_type_and_variant_identity_cannot_drift(places):
    """编辑同一事实时不能把成人票 ID 变成儿童票或公告。"""
    place = make_place(places)
    fact = places.create_fact(ADMIN, place.id, FactInput(**fact_body()))
    for changes in (dict(variant_key="child.day"), dict(value=dict(fact_type="notice", text="合成公告"))):
        with pytest.raises(InputError):
            places.update_fact(ADMIN, place.id, fact.id, FactUpdate(**fact_body(expected_version=1, **changes)))
    assert places.get_fact(ADMIN, place.id, fact.id).version == 1


def test_concurrent_candidate_edit_has_one_winner(places):
    """同一预期版本的两个编辑串行校验，失败方不能写出额外历史版本。"""
    place = make_place(places)
    fact = places.create_fact(ADMIN, place.id, FactInput(**fact_body()))
    update = FactUpdate(**fact_body(expected_version=1))
    def edit():
        """并发调用直接返回状态，便于核对事务竞争后的持久化版本数。"""
        try:
            return places.update_fact(ADMIN, place.id, fact.id, update).version
        except ConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: edit(), range(2)))
    assert sorted(map(str, results)) == ["2", "conflict"]
    with places.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM place_fact_versions WHERE fact_id=?", (fact.id,)).fetchone()[0] == 2


def test_candidate_data_never_enters_normal_retrieval(places, settings):
    """仅保存景点候选不创建公共发布或分块任务，不让 RAG 间接泄露候选正文。"""
    place = make_place(places)
    places.create_fact(ADMIN, place.id, FactInput(**fact_body()))
    search = KnowledgeSearchService(KnowledgeRepository(places.db), settings)
    assert search.search(USER, KnowledgeQuery(query="成人日间票", scope="public")).items == []
    with places.db.connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM kb_jobs").fetchone()[0] == 0


def test_failed_revision_does_not_move_pointer_or_damage_source(places):
    """新来源验证失败必须保留旧候选和历史；其他景点不能借事实 ID 访问此记录。"""
    place, other = make_place(places), make_place(places)
    fact = places.create_fact(ADMIN, place.id, FactInput(**fact_body()))
    bad_source = dict(document_id="missing", version=1, char_start=0, char_end=len(TEXT), quote=TEXT)
    with pytest.raises(InputError):
        places.update_fact(ADMIN, place.id, fact.id, FactUpdate(**fact_body(expected_version=1, source=bad_source)))
    assert places.get_fact(ADMIN, place.id, fact.id).version == 1
    with pytest.raises(NotFoundError):
        places.get_fact(ADMIN, other.id, fact.id)
    with pytest.raises(NotFoundError):
        places.get_fact(ADMIN, place.id, fact.id, 2)
    with pytest.raises(AppError) as denied:
        places.create(USER, PlaceInput(name="越权", city_code="510100"))
    assert denied.value.status_code == 403


def test_admin_boundary_covers_service_and_http(tmp_path):
    """可信解析器授予管理权；普通用户、工作区头、请求参数均不能授予管理权。"""
    def verified_session(request):
        """固定测试凭据模拟宿主验签后的 Actor，不能用于真实部署。"""
        actors = {"admin-session": ADMIN, "user-session": USER}
        actor = actors.get(request.headers.get("Authorization"))
        if actor is None:
            raise AppError("请先登录", code="unauthenticated", status_code=401)
        return actor
    app = create_app(Settings(_env_file=None, offline_demo=True, auth_mode="external", data_dir=tmp_path), actor_resolver=verified_session)
    admin, user = {"Authorization": "admin-session"}, {"Authorization": "user-session", "X-Workspace-Id": "curator"}
    with TestClient(app) as client:
        assert client.get("/api/places", params={"city_code": "510100"}).status_code == 401
        body = dict(name="合成公园", city_code="510100")
        assert client.post("/api/admin/places", headers=user, json=body).status_code == 403
        assert client.post("/api/admin/places", headers=admin, json={**body, "is_admin": True}).status_code == 422
        created = client.post("/api/admin/places", headers=admin, json=body)
        assert created.status_code == 200
        place_id = created.json()["id"]
        assert client.get(f"/api/places/{place_id}", headers=user).status_code == 200
        assert "facts" not in client.get(f"/api/places/{place_id}", headers=user).json()
        public_source(app.state.repo.db)
        base = f"/api/admin/places/{place_id}/facts"
        response = client.post(base, headers=admin, json=fact_body())
        assert response.status_code == 200 and response.json()["status"] == "candidate"
        fact_id = response.json()["id"]
        assert client.get(base, headers=user).status_code == 403
        assert client.get(f"{base}/{fact_id}?version=1", headers=user).status_code == 403
        assert client.post(base, headers=user, json=fact_body()).status_code == 403
        assert client.patch(f"{base}/{fact_id}", headers=user, json=fact_body(expected_version=1)).status_code == 403
        assert client.patch(f"/api/admin/places/{place_id}", headers=user, json={**body, "expected_version": 1}).status_code == 403
        assert client.post(base, headers=admin, json=fact_body(status="published")).status_code == 422
        for invalid in (fact_body(valid_from="2026-11-01", valid_to="2026-10-01"),
                        fact_body(value=dict(fact_type="opening_hours", timezone="not/a-zone", weekly=[dict(weekdays=[1], closed=True)]))):
            error = client.post(base, headers=admin, json=invalid)
            assert error.status_code == 422 and error.json()["error"]["code"] == "invalid_request"
            assert "input" not in error.json()["error"]["details"][0]
        assert client.get(base, headers=admin, params={"visit_date": "2026-11-01"}).json()[0]["date_applicability"] == "outside_declared_range"
        assert client.get("/api/places", headers=user, params={"city_code": "510100", "provider": "amap"}).status_code == 422
        assert client.get("/api/places", headers=user, params={"city_code": "wrong"}).status_code == 422


def test_local_mode_does_not_implicitly_grant_admin(client):
    """默认 local_user 不能靠工作区头变成管理员；部署者须显式注入可信身份。"""
    assert client.post("/api/admin/places", headers={"X-Workspace-Id": "admin"},
                       json=dict(name="合成", city_code="510100")).status_code == 403


def test_v3_upgrade_preserves_private_documents_and_backup(tmp_path):
    """模拟已建好的 v3 库升级，核对事务升级、正文保留与升级前一致快照。"""
    path = tmp_path / "upgrade.sqlite"
    db = Database(path)
    doc = DocumentService(KnowledgeRepository(db)).create_private(USER, PrivateDocumentInput(title="已有私密", content="保留原文"))
    with db.connect() as conn:
        for table in ("place_fact_versions", "place_facts", "place_provider_ids", "places"):
            conn.execute(f"DROP TABLE {table}")  # 固定本用例表名，不接收外部输入。
        conn.execute("PRAGMA user_version=3")
    upgraded = Database(path)
    assert KnowledgeRepository(upgraded).get(USER, doc.id).content == "保留原文"
    with upgraded.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("SELECT COUNT(*) FROM places").fetchone()[0] == 0
    backups = list(tmp_path.glob(f"*.pre-kb-v{SCHEMA_VERSION}.*.bak"))
    assert len(backups) == 1
    with sqlite3.connect(backups[0]) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 3
        assert conn.execute("SELECT content FROM kb_document_versions WHERE document_id=?", (doc.id,)).fetchone()[0] == "保留原文"
    Database(path)
    assert len(list(tmp_path.glob("*.bak"))) == 1
