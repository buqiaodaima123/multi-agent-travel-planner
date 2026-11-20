import pytest

from app.errors import ConflictError
from tests.helpers import FULL_REQ, create_trip, confirm_requirements


def test_save_reopen_modify_save_and_export(service):
    trip_id = create_trip(service)["trip"]["id"]
    view = confirm_requirements(service, trip_id)
    saved = service.save_trip(trip_id, view["draft"]["id"])
    first = saved["accepted_version"]
    assert first and saved["pending_action"] is None
    assert service.save_trip(trip_id, first["id"])["accepted_version"]["id"] == first["id"]
    service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    changed = service.execute_conditions(trip_id)
    assert service.view(trip_id)["accepted_version"]["id"] == first["id"]
    saved = service.save_trip(trip_id, changed["proposal"]["id"])
    second = service.view(trip_id)["accepted_version"]
    assert second["version_number"] == first["version_number"] + 1
    assert second["days"][0] == first["days"][0]
    assert second["days"][2] == first["days"][2]
    assert second["days"][1] != first["days"][1]
    assert saved["pending_action"] is None
    data, _ = service.export_trip(trip_id, "pdf", second["id"])
    assert data.startswith(b"%PDF-")
    assert service.view(trip_id)["accepted_version"]["id"] == second["id"]


def test_save_rejects_stale_target_and_unapplied_conditions(service):
    trip_id = create_trip(service)["trip"]["id"]
    view = confirm_requirements(service, trip_id)
    with pytest.raises(ConflictError):
        service.save_trip(trip_id, "old-version")
    service.update_requirements(trip_id, {"budget": FULL_REQ["budget"] + 1000})
    with pytest.raises(ConflictError, match="条件"):
        service.save_trip(trip_id, view["draft"]["id"])
    assert service.view(trip_id)["accepted_version"] is None


def test_save_api_requires_current_target(client):
    view = client.post("/api/trips", json={"requirements": FULL_REQ}).json()
    trip_id = view["trip"]["id"]
    view = client.post(f"/api/trips/{trip_id}/respond", json={"action": "confirm"}).json()
    endpoint = f"/api/trips/{trip_id}/save"
    assert client.post(endpoint, json={"target_id": "old"}).status_code == 409
    response = client.post(endpoint, json={"target_id": view["draft"]["id"]})
    assert response.status_code == 200
    assert response.json()["accepted_version"]
    assert response.json()["pending_action"] is None


def test_invalid_transport_mode_fails_before_external_search(client):
    assert client.post("/api/trips", json={"requirements": {**FULL_REQ, "allowed_modes": ["rail"]}}).status_code == 422
    view = client.post("/api/trips", json={"requirements": FULL_REQ}).json()
    response = client.patch(f"/api/trips/{view['trip']['id']}/requirements", json={"requirements": {"allowed_modes": ["rail"]}})
    assert response.status_code == 422
    assert "train" in response.json()["error"]["message"]
