from __future__ import annotations

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from tests.helpers import FULL_REQ


def test_health_reports_configuration(client):
    response = client.get("/api/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert data["offline_demo"] is True
    assert any(issue["code"] == "offline_demo" for issue in data["issues"])
    assert data["config"]["llm_configured"] is False


def test_api_create_confirm_accept_and_events(client):
    response = client.post(
        "/api/trips",
        json={"message": "", "requirements": FULL_REQ},
    )
    assert response.status_code == 200
    view = response.json()
    trip_id = view["trip"]["id"]
    assert view["pending_action"]["type"] == "requirements_confirmation"

    response = client.post(f"/api/trips/{trip_id}/respond", json={"action": "confirm"})
    assert response.status_code == 200
    view = response.json()
    assert view["pending_action"]["type"] == "plan_confirmation"
    assert view["draft"] is not None

    response = client.post(f"/api/trips/{trip_id}/respond", json={"action": "accept"})
    assert response.status_code == 200
    view = response.json()
    assert view["trip"]["stage"] == "accepted"
    assert view["accepted_version"]["version_number"] == 1

    events = client.get(f"/api/trips/{trip_id}/events").json()
    assert events
    assert any(event["agent"] == "planner" for event in events)
    assert any(event["agent"] == "validator" for event in events)

    doc = client.post(
        f"/api/trips/{trip_id}/documents",
        json={"title": "短攻略", "content": "第一天 15:00 西湖。"},
    ).json()
    review = client.post(f"/api/trips/{trip_id}/documents/{doc['id']}/review")
    assert review.status_code == 200
    assert review.json()["citations"]

    memory = client.post("/api/memory/proposals", json={"key": "pace", "value": "轻松节奏"}).json()
    assert client.post(f"/api/memory/{memory['id']}/confirm").status_code == 200
    assert client.get("/api/memory").json()["confirmed"]


def test_api_missing_key_is_explicit(tmp_path):
    settings = Settings(offline_demo=False, llm_api_key="", data_dir=tmp_path)
    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/api/health")
        assert health.status_code == 200
        assert health.json()["status"] == "configuration_required"
        assert any(issue["code"] == "llm_not_configured" for issue in health.json()["issues"])
        response = client.post("/api/trips", json={"message": "去杭州", "requirements": {}})
        assert response.status_code == 409
        body = response.json()
        assert body["error"]["code"] == "configuration_required"
        assert "LLM_API_KEY" in body["error"]["message"]


def test_api_requirements_patch_and_validation(client):
    created = client.post(
        "/api/trips",
        json={"message": "两人从哈尔滨去杭州玩三天", "requirements": {"origin_city": "哈尔滨", "destination_city": "杭州", "duration_days": 3}},
    ).json()
    trip_id = created["trip"]["id"]
    assert created["pending_action"]["type"] == "clarification"
    patch = {
        "start_date": "2026-11-06",
        "end_date": "2026-11-08",
        "earliest_departure": "06:30",
        "latest_return": "22:00",
        "budget": 6000,
        "travelers": {"adults": 2},
        "hotel": {"booked": True, "name": "杭州西湖国宾馆", "address": "西湖边", "total_price": 1800},
    }
    response = client.patch(f"/api/trips/{trip_id}/requirements", json={"requirements": patch, "continue_run": True})
    assert response.status_code == 200
    assert response.json()["pending_action"]["type"] == "plan_confirmation"
    assert response.json()["requirements"]["end_date"] == "2026-11-08"

    bad = client.post("/api/trips", json={"message": "", "requirements": {"start_date": "not-a-date"}})
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "invalid_input"

def test_memory_can_be_rejected_before_it_takes_effect(client):
    memory = client.post(
        "/api/memory/proposals",
        json={"key": "pace", "value": "紧凑节奏", "source_text": "用户说想排满"},
    ).json()
    assert memory["status"] == "pending"
    rejected = client.post(f"/api/memory/{memory['id']}/reject")
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"
    data = client.get("/api/memory").json()
    assert not data["confirmed"]
    assert any(item["id"] == memory["id"] for item in data["rejected"])
