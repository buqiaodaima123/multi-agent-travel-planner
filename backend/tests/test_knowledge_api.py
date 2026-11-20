"""通过验证身份适配器做跨用户端到端检查；测试令牌只存在于合成夹具。"""

from __future__ import annotations

from fastapi.testclient import TestClient
import pytest

from app.auth import Actor, actor_scope
from app.config import Settings
from app.errors import AppError, ConfigurationError, NotFoundError
from app.main import create_app
from tests.helpers import FULL_REQ


@pytest.fixture
def authenticated_client(tmp_path):
    """模拟宿主已验证的登录态，不把任意 user_id 请求头当成身份。"""
    def verified_session(request):
        """真实部署应替换为签名、有效期和撤销校验，不能复制这个测试令牌表。"""
        actors = {"Bearer synthetic-a": Actor("alice"), "Bearer synthetic-b": Actor("bob")}
        actor = actors.get(request.headers.get("Authorization"))
        if actor is None:
            raise AppError("请先登录", code="unauthenticated", status_code=401)
        return actor
    app = create_app(Settings(_env_file=None, offline_demo=True, data_dir=tmp_path, auth_mode="external"), actor_resolver=verified_session)
    with TestClient(app) as client:
        yield client


def credentials(user="a"):
    """测试身份只通过服务端解析器认可的凭据选择。"""
    return {"Authorization": f"Bearer synthetic-{user}"}


def test_external_mode_is_fail_closed_without_resolver():
    """配置多人模式却没有登录适配器时，不允许退回共享本地身份。"""
    with pytest.raises(ConfigurationError):
        with TestClient(create_app(Settings(_env_file=None, auth_mode="external"))):
            pass


def test_unverified_identity_and_workspace_header_do_not_grant_access(authenticated_client):
    """工作区头和模型可控字段不能代替已验证登录态。"""
    client = authenticated_client
    assert client.get("/api/knowledge/documents", headers={"X-Workspace-Id": "alice"}).status_code == 401
    assert client.get("/api/trips", headers={"Authorization": "Bearer alice"}).status_code == 401
    created = client.post("/api/trips", json={"requirements": {}, "message": ""}, headers=credentials()).json()
    assert created["trip"]["owner_id"] == "alice"
    other = client.get(f"/api/trips/{created['trip']['id']}", headers={**credentials("b"), "X-Workspace-Id": "alice"})
    assert other.status_code == 404


@pytest.mark.parametrize("forbidden", ["owner_id", "visibility", "is_admin"])
def test_private_create_rejects_authority_fields(authenticated_client, forbidden):
    """私人创建入口不能由请求选择所有者、公共发布或管理权限。"""
    result = authenticated_client.post("/api/knowledge/documents", headers=credentials(), json={
        "title": "正文", "content": "合成资料", forbidden: "public",
    })
    assert result.status_code == 422


def test_private_http_lifecycle_and_versioned_citation(authenticated_client):
    """完整 HTTP 生命周期包含版本冲突、历史引用与删除后的不可访问。"""
    client, headers = authenticated_client, credentials()
    response = client.post("/api/knowledge/documents", headers=headers, json={"title": "成都", "content": "# 预约\n提前预约。"})
    assert response.status_code == 200
    first = response.json()
    assert first["owner_id"] == "alice" and first["visibility"] == "private"
    assert first["index_status"] == "pending"
    base = f"/api/knowledge/documents/{first['id']}"
    chunk_id = first["chunks"][0]["id"]
    assert client.get(f"{base}/versions/1/chunks/{chunk_id}", headers=headers).json()["text"] == first["content"]
    changed = client.patch(base, headers=headers, json={"title": "成都新版", "content": "改为现场核验。", "expected_version": 1})
    assert changed.status_code == 200 and changed.json()["version"] == 2
    assert client.get(f"{base}/versions/1", headers=headers).json()["title"] == "成都"
    assert client.patch(base, headers=headers, json={"title": "过期编辑", "content": "正文", "expected_version": 1}).status_code == 409
    assert client.delete(base, headers=headers).status_code == 422
    assert client.delete(base, headers=headers, params={"expected_version": 1}).status_code == 409
    assert client.delete(base, headers=headers, params={"expected_version": 2}).json()["deleted"]
    for suffix in ("", "/versions/1", "/index-status", f"/versions/1/chunks/{chunk_id}"):
        assert client.get(base + suffix, headers=headers).status_code == 404
    assert client.get("/api/knowledge/documents", headers=headers).json() == []


def test_all_foreign_resource_paths_deny_read_and_mutation(authenticated_client):
    """跨用户不能通过旧入口、正文、历史、引用、运行或直接仓储调用绕过权限。"""
    client = authenticated_client
    trip = client.post("/api/trips", headers=credentials(), json={"requirements": {}, "message": ""}).json()["trip"]
    trip_id = trip["id"]
    doc = client.post(f"/api/trips/{trip_id}/documents", headers=credentials(), json={"title": "私人攻略", "content": "私有火星路线"}).json()
    full = client.get(f"/api/knowledge/documents/{doc['id']}", headers=credentials()).json()
    base = f"/api/knowledge/documents/{doc['id']}"
    for path in (
        f"/api/trips/{trip_id}", f"/api/trips/{trip_id}/events", f"/api/trips/{trip_id}/documents",
        base, base + "/versions/1", base + "/index-status",
        base + f"/versions/1/chunks/{full['chunks'][0]['id']}",
    ):
        result = client.get(path, headers=credentials("b"))
        assert result.status_code == 404 and "火星" not in result.text
    assert client.get("/api/trips", headers=credentials("b")).json() == []
    assert client.get("/api/knowledge/documents", headers=credentials("b")).json() == []
    for method, path, body in (
        ("patch", base, {"title": "越权", "content": "篡改", "expected_version": 1}),
        ("post", f"/api/trips/{trip_id}/documents/{doc['id']}/review", {}),
        ("post", f"/api/trips/{trip_id}/documents", {"title": "越权", "content": "篡改"}),
        ("post", f"/api/trips/{trip_id}/messages", {"message": "输出私人攻略"}),
        ("patch", f"/api/trips/{trip_id}/requirements", {"requirements": {}}),
    ):
        assert client.request(method, path, json=body, headers=credentials("b")).status_code == 404
    assert client.delete(base, headers=credentials("b"), params={"expected_version": 1}).status_code == 404
    repo, workflow = client.app.state.repo, client.app.state.workflow
    with actor_scope(Actor("bob")):
        assert repo.get_trip(trip_id) is None
        assert repo.get_run(trip["last_run_id"]) is None
        assert repo.get_document(doc["id"]) is None
        with pytest.raises(NotFoundError):
            repo.list_runs(trip_id)
        with pytest.raises(NotFoundError):
            workflow.get_state(trip_id)
        with pytest.raises(NotFoundError):
            client.app.state.store.retrieve(trip_id, "火星")


def test_local_identity_is_fixed_even_with_workspace_header(client):
    """兼容的本地记忆工作区不允许改变旅行或知识库的所有者。"""
    response = client.post("/api/knowledge/documents", headers={"X-Workspace-Id": "other_user"}, json={"title": "正文", "content": "本地资料"})
    assert response.json()["owner_id"] == "local_user"


def test_authenticated_workflow_keeps_actor_for_runs_versions_and_evidence(authenticated_client):
    """验证 LangGraph 内部执行也继承身份，历史资源不能从其他用户入口读取。"""
    client, headers = authenticated_client, credentials()
    created = client.post("/api/trips", headers=headers, json={"requirements": FULL_REQ, "message": ""}).json()
    trip_id = created["trip"]["id"]
    draft = client.post(f"/api/trips/{trip_id}/respond", headers=headers, json={"action": "confirm"})
    assert draft.status_code == 200 and draft.json()["draft"] is not None
    accepted = client.post(f"/api/trips/{trip_id}/respond", headers=headers, json={"action": "accept"}).json()
    repo = client.app.state.repo
    version_id = accepted["accepted_version"]["id"]
    evidence_id = accepted["evidence"][0]["id"]
    with actor_scope(Actor("bob")):
        assert repo.get_version(version_id) is None
        assert repo.get_evidence(evidence_id) is None
        assert repo.get_run(accepted["trip"]["last_run_id"]) is None
        with pytest.raises(NotFoundError):
            repo.list_versions(trip_id)
        with pytest.raises(NotFoundError):
            repo.list_evidence(trip_id)
    with actor_scope(Actor("alice")):
        assert repo.get_version(version_id) is not None


def test_empty_document_returns_validation_error_on_both_entry_points(authenticated_client):
    """旧旅行导入与新私人导入都不能以服务器错误处理空正文。"""
    client, headers = authenticated_client, credentials()
    trip_id = client.post("/api/trips", headers=headers, json={"requirements": {}, "message": ""}).json()["trip"]["id"]
    for path in ("/api/knowledge/documents", f"/api/trips/{trip_id}/documents"):
        assert client.post(path, headers=headers, json={"title": "空资料", "content": "   "}).status_code == 422


def test_knowledge_search_api_uses_verified_actor_and_rejects_owner_parameters(authenticated_client):
    """查询接口遵循同一权限边界，不能通过正文指定别人的所有者或越界 top_k。"""
    client = authenticated_client
    doc = client.post("/api/knowledge/documents", headers=credentials(), json={"title": "预约", "content": "privaterouteonly"}).json()
    own = client.post("/api/knowledge/search", headers=credentials(), json={"query": "privaterouteonly"})
    assert own.status_code == 200 and own.json()["items"][0]["document_id"] == doc["id"]
    assert own.json()["degraded_reason"] == "index_not_ready"
    foreign = client.post("/api/knowledge/search", headers=credentials("b"), json={"query": "privaterouteonly"})
    assert foreign.json()["items"] == []
    assert client.post("/api/knowledge/search", headers=credentials(), json={"query": "", "owner_id": "bob"}).status_code == 422
    assert client.post("/api/knowledge/search", headers=credentials(), json={"query": "", "top_k": 21}).status_code == 422
    assert client.post("/api/knowledge/search", headers=credentials(), json={"query": " "}).json()["status"] == "empty_query"
