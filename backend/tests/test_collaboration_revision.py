import time

import pytest

from app.api.schemas import CollaborationRevisionRequest
from app.errors import ConflictError, InputError
from tests.helpers import create_trip, confirm_requirements


def saved_trip(service):
    trip_id = create_trip(service)["trip"]["id"]
    draft = confirm_requirements(service, trip_id)["draft"]
    return service.save_trip(trip_id, draft["id"])


def request(base, **changes):
    return CollaborationRevisionRequest(**{
        "request_id": "cp_test", "base_version_id": base["id"], "scope_day_indexes": [1],
        "instruction": "第二天改成室内活动，第一天和第三天别动，酒店不换。", **changes})


def wait(service, trip_id):
    deadline = time.monotonic() + 30
    while service.is_planning(trip_id) and time.monotonic() < deadline:
        time.sleep(.05)
    assert not service.is_planning(trip_id)
    return service.view(trip_id)


def test_shared_revision_review_save_and_duplicate_are_bounded(service):
    view = saved_trip(service)
    trip_id, base = view["trip"]["id"], view["accepted_version"]
    body = request(base)
    service.begin_collaboration_revision(trip_id, body)
    service.begin_collaboration_revision(trip_id, body)
    changed = wait(service, trip_id)
    result = service.collaboration_revision_status(trip_id, body.request_id)
    assert result["status"] == "reviewing"
    assert changed["accepted_version"]["id"] == base["id"]
    assert changed["proposal"]["scope_day_indexes"] == [1]
    assert changed["proposal"]["diff"]["unchanged_day_indexes"] == [0, 2]
    before = len(changed["proposals"])
    assert service.begin_collaboration_revision(trip_id, body)["target_id"] == result["target_id"]
    assert len(service.view(trip_id)["proposals"]) == before
    saved = service.save_trip(trip_id, result["target_id"])["accepted_version"]
    assert saved["version_number"] == 2
    assert saved["days"][0] == base["days"][0]
    assert saved["days"][2] == base["days"][2]
    assert saved["days"][1] != base["days"][1]
    locked = lambda days: [(i["title"], i["location"], i["cost"]) for day in days for i in day["items"] if i["locked"]]
    assert locked(saved["days"]) == locked(base["days"])
    assert service.collaboration_revision_status(trip_id, body.request_id)["status"] == "saved"
    assert service.collaboration_revision_status(trip_id, body.request_id)["saved_version_id"] == saved["id"]
    assert service.begin_collaboration_revision(trip_id, body)["status"] == "saved"


def test_cancel_shared_revision_keeps_formal_version(service):
    view = saved_trip(service)
    trip_id, base = view["trip"]["id"], view["accepted_version"]
    service.begin_collaboration_revision(trip_id, request(base))
    wait(service, trip_id)
    service.respond(trip_id, "cancel", {})
    assert service.collaboration_revision_status(trip_id, "cp_test")["status"] == "cancelled"
    assert service.view(trip_id)["accepted_version"]["id"] == base["id"]
    assert service.view(trip_id)["condition_updates"]["last_update"] is None


def test_stale_scope_and_changed_conditions_are_rejected(service):
    view = saved_trip(service)
    trip_id, base = view["trip"]["id"], view["accepted_version"]
    with pytest.raises(ConflictError):
        service.begin_collaboration_revision(trip_id, request(base, base_version_id="old"))
    with pytest.raises(InputError):
        service.begin_collaboration_revision(trip_id, request(base, scope_day_indexes=[5]))
    service.update_requirements(trip_id, {"budget": 9000})
    with pytest.raises(ConflictError):
        service.begin_collaboration_revision(trip_id, request(base))
    assert service.view(trip_id)["accepted_version"]["id"] == base["id"]


def test_failure_can_retry_same_request_without_changing_original(service, monkeypatch):
    view = saved_trip(service)
    trip_id, base = view["trip"]["id"], view["accepted_version"]
    original = service.workflow.start
    def fail(*args, **kwargs):
        raise RuntimeError("supplier unavailable")
    monkeypatch.setattr(service.workflow, "start", fail)
    service.begin_collaboration_revision(trip_id, request(base))
    wait(service, trip_id)
    assert service.collaboration_revision_status(trip_id, "cp_test")["status"] == "failed"
    assert service.view(trip_id)["accepted_version"]["id"] == base["id"]
    monkeypatch.setattr(service.workflow, "start", original)
    service.begin_collaboration_revision(trip_id, request(base))
    wait(service, trip_id)
    assert service.collaboration_revision_status(trip_id, "cp_test")["status"] == "reviewing"
    with pytest.raises(ConflictError):
        service.begin_collaboration_revision(trip_id, request(base, scope_day_indexes=[0]))
