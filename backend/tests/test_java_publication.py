from copy import deepcopy
import time

import pytest

from app.api.publications import Publications, ProjectRequest
from app.api.schemas import CollaborationRevisionRequest
from app.domain.models import ItineraryVersion, VersionStatus
from app.errors import ConflictError
from tests.helpers import create_trip, confirm_requirements


def prepared_draft(service):
    trip_id = create_trip(service)["trip"]["id"]
    draft = confirm_requirements(service, trip_id)["draft"]
    service.settings.auth_mode = "internal"
    service.repo.java_publication_managed = True
    bridge = Publications(service)
    receipt = bridge.prepare(trip_id, draft["id"])
    return trip_id, bridge, receipt


def command(receipt, publication="pub_test"):
    version = deepcopy(receipt["version"])
    version["status"] = "accepted"
    return ProjectRequest(publication_id=publication, receipt_id=receipt["receipt_id"], version=version)


def test_prepare_has_no_publication_and_java_projection_is_idempotent(service):
    trip, bridge, receipt = prepared_draft(service)
    assert service.view(trip)["accepted_version"] is None
    with pytest.raises(ConflictError, match="Java"):
        service.save_trip(trip, receipt["target_id"])
    with pytest.raises(ConflictError, match="Java"):
        service.respond(trip, "accept", {})
    with pytest.raises(ConflictError, match="Java"):
        service.repo.accept_version(trip, ItineraryVersion.model_validate(receipt["version"]))
    with pytest.raises(ConflictError):
        service.repo.save_version(command(receipt).version)
    body = command(receipt)
    bridge.project(trip, body)
    first = service.view(trip)
    assert first["accepted_version"]["id"] == body.version.id
    assert first["pending_action"] is None
    assert service.workflow.get_pending(trip) is None
    with pytest.raises(ConflictError):
        service.repo.set_version_status(body.version.id, VersionStatus.REJECTED)
    bridge.project(trip, body)
    assert len(service.view(trip)["versions"]) == len(first["versions"])
    history=service.workflow.history.list(trip)["items"]
    assert sum(row["content"].get("publication_id")=="pub_test" for row in history)==1
    with pytest.raises(ConflictError):
        bridge.project(trip, command(receipt, "another_publication"))


def test_projection_rejects_tampering_and_wrong_base(service):
    trip, bridge, receipt = prepared_draft(service)
    second = bridge.prepare(trip, receipt["target_id"])
    tampered = command(receipt)
    tampered.version.budget.total += 1
    with pytest.raises(ConflictError):
        bridge.project(trip, tampered)
    assert service.view(trip)["accepted_version"] is None
    bridge.project(trip, command(receipt))
    with pytest.raises(ConflictError):
        bridge.project(trip, command(second, "pub_stale"))


def test_projection_recovers_checkpoint_gap(service, monkeypatch):
    trip, bridge, receipt = prepared_draft(service)
    original = service.workflow.graph.update_state
    def crash(*args, **kwargs):
        raise RuntimeError("checkpoint unavailable")
    monkeypatch.setattr(service.workflow.graph, "update_state", crash)
    with pytest.raises(RuntimeError):
        bridge.project(trip, command(receipt))
    assert service.repo.require_trip(trip).accepted_version_id == receipt["version"]["id"]
    monkeypatch.setattr(service.workflow.graph, "update_state", original)
    bridge.project(trip, command(receipt))
    assert service.workflow.get_pending(trip) is None


def test_java_projection_supports_next_collaborative_revision(service):
    trip, bridge, receipt = prepared_draft(service)
    bridge.project(trip, command(receipt))
    base = service.view(trip)["accepted_version"]
    request = CollaborationRevisionRequest(request_id="cp_projection",base_version_id=base["id"],
        scope_day_indexes=[1],instruction="第二天改成室内活动，第一天和第三天别动，酒店不换。")
    service.begin_collaboration_revision(trip, request)
    until = time.monotonic()+30
    while service.is_planning(trip) and time.monotonic()<until:
        time.sleep(.05)
    changed = service.view(trip)
    assert changed["proposal"]
    prepared = bridge.prepare(trip, changed["proposal"]["id"])
    assert service.view(trip)["accepted_version"]["id"] == base["id"]
    bridge.project(trip, command(prepared, "pub_second"))
    saved = service.view(trip)["accepted_version"]
    assert saved["version_number"] == 2
    assert saved["days"][0] == base["days"][0]
    assert saved["days"][2] == base["days"][2]
    assert service.collaboration_revision_status(trip, request.request_id)["status"] == "saved"
    bridge.project(trip, command(receipt))
    assert service.view(trip)["accepted_version"]["id"] == saved["id"]
    assert service.workflow.get_state(trip)["outcome"]["version_id"] == saved["id"]
