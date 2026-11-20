"""内部任务契约：签名身份、幂等提交与运行归属。

这些用例保护里程碑 1 的核心承诺：Java 侧传入的 userId 成为 Python 侧的真实身份，
未签名或签名错误的调用一律拒绝，重复提交不会创建第二个任务。
"""

from __future__ import annotations

import json
import time

import pytest
from fastapi.testclient import TestClient

from app.auth import Actor, actor_scope
from app.config import Settings
from app.errors import AppError
from app.internal_auth import ACTOR_HEADER, SIGNATURE_HEADER, TIMESTAMP_HEADER, sign_request
from app.main import create_app
from tests.helpers import d

SECRET = "test-internal-secret"
PATH = "/internal/agent-runs"


@pytest.fixture
def internal_client(tmp_path):
    settings = Settings(
        _env_file=None, offline_demo=True, llm_api_key="", data_dir=tmp_path,
        auth_mode="internal", internal_api_secret=SECRET,
    )
    with TestClient(create_app(settings)) as client:
        yield client


def signed_headers(method: str, path: str, body: bytes, *, actor: str = "u_test_01",
                   secret: str = SECRET, timestamp: int | None = None) -> dict[str, str]:
    stamp = str(timestamp if timestamp is not None else int(time.time()))
    return {
        "content-type": "application/json",
        ACTOR_HEADER: actor,
        TIMESTAMP_HEADER: stamp,
        SIGNATURE_HEADER: sign_request(secret, method, path, stamp, body),
    }


def signed_get(client, path: str, *, actor: str = "u_test_01", secret: str = SECRET):
    """GET 没有正文，仍要覆盖方法、路径、时间戳；签名规则与 POST 完全一致。"""
    headers = signed_headers("GET", path, b"", actor=actor, secret=secret)
    headers.pop("content-type", None)
    return client.get(path, headers=headers)


def test_missing_signature_is_rejected(internal_client):
    response = internal_client.post(PATH, json={"runId": "run_missing_sig_0001", "message": "杭州三天"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthenticated"


def test_wrong_signature_is_rejected(internal_client):
    body = json.dumps({"runId": "run_bad_sig_0001", "message": "杭州三天"}).encode()
    headers = signed_headers("POST", PATH, body, secret="wrong-secret")
    response = internal_client.post(PATH, content=body, headers=headers)
    assert response.status_code == 401


def test_expired_timestamp_is_rejected(internal_client):
    body = json.dumps({"runId": "run_expired_0001", "message": "杭州三天"}).encode()
    headers = signed_headers("POST", PATH, body, timestamp=int(time.time()) - 3600)
    response = internal_client.post(PATH, content=body, headers=headers)
    assert response.status_code == 401


def test_body_tampering_breaks_signature(internal_client):
    signed_body = json.dumps({"runId": "run_tamper_0001", "message": "杭州三天"}).encode()
    headers = signed_headers("POST", PATH, signed_body)
    tampered = json.dumps({"runId": "run_tamper_0001", "message": "北京三天"}).encode()
    response = internal_client.post(PATH, content=tampered, headers=headers)
    assert response.status_code == 401


def test_submit_returns_accepted_run_and_uses_signed_identity(internal_client):
    payload = {
        "runId": "run_owner_check_0001",
        "message": "10月1日从哈尔滨去杭州玩3天，2个人，预算3000元",
        "requirements": {
            "origin_city": "哈尔滨", "destination_city": "杭州",
            "start_date": d(17), "end_date": d(19),
            "duration_days": 3, "budget": 3000,
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = signed_headers("POST", PATH, body, actor="u_java_01")
    response = internal_client.post(PATH, content=body, headers=headers)
    assert response.status_code == 202, response.text
    data = response.json()
    assert data["runId"] == "run_owner_check_0001"
    assert data["actorId"] == "u_java_01"
    assert data["status"] in {"queued", "running", "succeeded", "needs_input"}

    # 等待任务创建出旅行，再核对归属：签名身份必须是旅行所有者。
    app = internal_client.app
    run = data
    for _ in range(120):
        snapshot = signed_get(internal_client, f"/internal/agent-runs/{data['runId']}", actor="u_java_01")
        assert snapshot.status_code == 200, snapshot.text
        run = snapshot.json()
        if run["tripId"]:
            break
        time.sleep(0.5)
    trip_id = run["tripId"]
    assert trip_id, "任务没有创建旅行"

    service = app.state.service
    with actor_scope(Actor("u_java_01")):
        assert service.repo.require_trip(trip_id).owner_id == "u_java_01"
    with actor_scope(Actor("u_other_02")):
        with pytest.raises(AppError):
            service.repo.require_trip(trip_id)


def test_same_run_id_is_idempotent(internal_client):
    payload = {"runId": "run_idem_0001", "message": "杭州三天",
               "requirements": {"origin_city": "哈尔滨", "destination_city": "杭州",
                                "start_date": d(17), "end_date": d(19), "duration_days": 3}}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = signed_headers("POST", PATH, body)
    first = internal_client.post(PATH, content=body, headers=headers)
    second = internal_client.post(PATH, content=body, headers=headers)
    assert first.status_code == 202 and second.status_code == 202
    assert first.json()["runId"] == second.json()["runId"]
    assert first.json()["tripId"] == second.json()["tripId"]


def test_budget_exceeded_is_needs_input_with_issues(internal_client):
    """核验未通过不是"失败"：任务结束但没有方案，原因要能带回给调用方。"""
    payload = {
        "runId": "run_budget_0001",
        "message": "从哈尔滨去杭州玩3天，预算1元",
        "requirements": {
            "origin_city": "哈尔滨", "destination_city": "杭州",
            "start_date": d(17), "end_date": d(19), "duration_days": 3,
            "budget": 1,
            "earliest_departure": d(17) + "T06:00:00", "latest_return": d(19) + "T22:00:00",
        },
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    response = internal_client.post(PATH, content=body, headers=signed_headers("POST", PATH, body))
    assert response.status_code == 202
    run_id = response.json()["runId"]

    run = response.json()
    for _ in range(120):
        snapshot = signed_get(internal_client, f"/internal/agent-runs/{run_id}")
        assert snapshot.status_code == 200
        run = snapshot.json()
        if run["status"] not in {"queued", "running"}:
            break
        time.sleep(0.5)

    assert run["status"] == "needs_input", run
    assert run["error"] is None
    assert run["progress"]["pendingType"] == "unresolved_issues"
    codes = {issue["code"] for issue in run["progress"]["issues"]}
    assert any(code.startswith("budget") for code in codes), codes


def test_run_id_cannot_be_reused_by_another_actor(internal_client):
    payload = {"runId": "run_conflict_0001", "message": "杭州三天"}
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    assert internal_client.post(PATH, content=body, headers=signed_headers("POST", PATH, body, actor="u_first_01")).status_code == 202
    reused = internal_client.post(
        PATH, content=body, headers=signed_headers("POST", PATH, body, actor="u_second_02"))
    assert reused.status_code == 409
