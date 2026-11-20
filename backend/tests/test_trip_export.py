"""文件导出贯通草案保存、后续修改及重复下载。"""
from io import BytesIO

import pytest
from PIL import Image

from app.errors import AppError, ConflictError
from tests.helpers import FULL_REQ, create_trip, confirm_requirements


def draft_trip(service):
    trip_id = create_trip(service)["trip"]["id"]
    return confirm_requirements(service, trip_id)


def test_export_draft_pdf_and_reexport_png(service):
    view = draft_trip(service)
    trip_id = view["trip"]["id"]
    data, filename = service.export_trip(trip_id, "pdf", view["draft"]["id"])
    assert data.startswith(b"%PDF-") and filename.endswith(".pdf")
    saved = service.view(trip_id)
    assert saved["pending_action"] is None
    assert saved["accepted_version"]["days"] == view["draft"]["days"]
    count = len(saved["versions"])
    data, filename = service.export_trip(trip_id, "png", saved["accepted_version"]["id"])
    image = Image.open(BytesIO(data))
    assert image.format == "PNG" and image.width == 1190 and image.height > 1684
    assert filename.endswith(".png")
    assert len(service.view(trip_id)["versions"]) == count


def test_export_revision_contains_full_itinerary(service, monkeypatch):
    view = draft_trip(service)
    trip_id = view["trip"]["id"]
    service.export_trip(trip_id, "pdf", view["draft"]["id"])
    before = service.view(trip_id)["accepted_version"]
    changed = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    changed = service.execute_conditions(trip_id)
    captured = []
    def render(req, version, **kwargs):
        captured.append(version)
        return b"%PDF-test"
    monkeypatch.setattr("app.domain.trip_export.render_trip", render)
    service.export_trip(trip_id, "pdf", changed["proposal"]["id"])
    after = service.view(trip_id)["accepted_version"]
    assert after["version_number"] == 2
    assert len(captured[0].days) == 3
    assert after["days"][0] == before["days"][0]
    assert after["days"][2] == before["days"][2]
    assert after["days"][1] != before["days"][1]


def test_failed_render_and_stale_target_keep_draft(service, monkeypatch):
    view = draft_trip(service)
    trip_id = view["trip"]["id"]
    with pytest.raises(ConflictError):
        service.export_trip(trip_id, "pdf", "old-version")
    def fail(*args, **kwargs):
        raise AppError("字体不可用", code="export_font_unavailable", status_code=503)
    monkeypatch.setattr("app.domain.trip_export.render_trip", fail)
    with pytest.raises(AppError):
        service.export_trip(trip_id, "pdf", view["draft"]["id"])
    after = service.view(trip_id)
    assert after["accepted_version"] is None
    assert after["draft"]["id"] == view["draft"]["id"]


def test_export_api_download_headers_and_formats(client):
    view = client.post("/api/trips", json={"requirements": FULL_REQ}).json()
    trip_id = view["trip"]["id"]
    endpoint = f"/api/trips/{trip_id}/export"
    assert client.post(endpoint, json={"format": "pdf", "target_id": "none"}).status_code == 409
    view = client.post(f"/api/trips/{trip_id}/respond", json={"action": "confirm"}).json()
    assert client.post(endpoint, json={"format": "docx", "target_id": view["draft"]["id"]}).status_code == 422
    result = client.post(endpoint, json={"format": "pdf", "target_id": view["draft"]["id"]})
    assert result.status_code == 200
    assert result.headers["content-type"] == "application/pdf"
    assert "attachment;" in result.headers["content-disposition"]
    assert "filename*=UTF-8''" in result.headers["content-disposition"]
    assert result.headers["cache-control"] == "no-store"
    assert result.content.startswith(b"%PDF-")
