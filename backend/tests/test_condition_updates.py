from unittest.mock import patch

from tests.helpers import create_trip, planned_trip


def test_three_messages_save_without_planning_or_model(service):
    view = create_trip(service)
    trip_id = view["trip"]["id"]
    with patch.object(service.workflow, "start", side_effect=AssertionError("unexpected planning")), patch.object(service, "_coordinator_merge", side_effect=AssertionError("unexpected model")):
        for text in ("预算3000", "来回也可以坐火车", "酒店便宜点"):
            view = service.send_message(trip_id, text)
    assert view["requirements"]["budget"] == 3000
    assert "train" in view["requirements"]["allowed_modes"]
    assert view["requirements"]["spending_style"] == "economy"
    assert view["condition_updates"]["count"] > 0
    assert view["draft"] is None


def test_repeated_budget_collapses_and_undo_survives_reload(service):
    trip_id = create_trip(service)["trip"]["id"]
    service.send_message(trip_id, "预算3000")
    service.send_message(trip_id, "预算4000")
    view = service.view(trip_id)
    assert len([c for c in view["condition_updates"]["changes"] if c["field"] == "budget"]) == 1
    assert service.undo_conditions(trip_id)["requirements"]["budget"] == 3000
    assert service.undo_conditions(trip_id, all_changes=True)["requirements"]["budget"] == 6500


def test_patch_saves_while_draft_pending(service):
    trip_id = create_trip(service)["trip"]["id"]
    original = service.respond(trip_id, "confirm", {})
    with patch.object(service.workflow, "start", side_effect=AssertionError("unexpected planning")):
        view = service.update_requirements(trip_id, {"budget": 8000})
    assert view["draft"]["id"] == original["draft"]["id"]
    assert view["condition_updates"]["count"] > 0


def test_execute_uses_latest_budget_not_checkpoint(service):
    trip_id = create_trip(service)["trip"]["id"]
    service.update_requirements(trip_id, {"budget": 8000})
    view = service.respond(trip_id, "confirm", {})
    assert view["pending_action"]["type"] == "plan_confirmation"
    assert view["draft"]["budget"]["limit"] == 8000
    assert view["condition_updates"]["count"] == 0


def test_explicit_combined_message_executes_once(service):
    trip_id = create_trip(service)["trip"]["id"]
    with patch.object(service.workflow, "start", wraps=service.workflow.start) as start:
        view = service.send_message(trip_id, "预算8000，并重新规划")
    assert start.call_count == 1
    assert view["draft"]["budget"]["limit"] == 8000


def test_local_revision_is_staged_then_applied(service):
    original = planned_trip(service)
    trip_id = original["trip"]["id"]
    saved = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    assert saved["proposal"] is None
    assert saved["condition_updates"]["instructions"][0]["scope"] == [1]
    view = service.execute_conditions(trip_id)
    assert view["proposal"]["scope_day_indexes"] == [1]
    assert view["accepted_version"] == original["accepted_version"]
    assert view["condition_updates"]["count"] == 0


def test_hypothetical_does_not_write_or_plan(service):
    trip_id = create_trip(service)["trip"]["id"]
    before = service.view(trip_id)["requirements"]
    with patch.object(service.workflow, "start", side_effect=AssertionError("unexpected planning")):
        view = service.send_message(trip_id, "如果预算改成3000再重新规划呢？")
    assert view["requirements"] == before
    assert view["condition_updates"]["count"] == 0


def test_rebuild_draft_after_saved_changes(service):
    trip_id = create_trip(service)["trip"]["id"]
    original = service.respond(trip_id, "confirm", {})
    service.update_requirements(trip_id, {"budget": 8500})
    view = service.execute_conditions(trip_id)
    assert view["draft"]["id"] != original["draft"]["id"]
    assert view["draft"]["budget"]["limit"] == 8500


def test_patch_default_does_not_execute(client):
    from tests.helpers import FULL_REQ
    view = client.post('/api/trips', json={"requirements": FULL_REQ}).json()
    response = client.patch('/api/trips/' + view["trip"]["id"] + '/requirements', json={"requirements": {"budget": 8000}})
    assert response.status_code == 200
    assert response.json()["draft"] is None


def test_negated_execution_never_runs(service):
    trip_id = create_trip(service)["trip"]["id"]
    with patch.object(service.workflow, "start", side_effect=AssertionError("unexpected planning")):
        view = service.send_message(trip_id, "预算改成8000，但不要重新规划")
    assert view["requirements"]["budget"] == 8000
    assert view["draft"] is None


def test_interest_change_reuses_transport_and_records_applied_conditions(service):
    """只改兴趣时不重新查询交通；当前条件与方案采用的条件可区分。"""
    from tests.helpers import planned_trip

    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    before = sum(1 for event in service.events(trip_id) if event["event_type"] == "candidate_layers")
    service.update_requirements(trip_id, {"interests": ["博物馆"]})
    view = service.execute_conditions(trip_id)
    assert view["pending_action"]["type"] == "plan_confirmation"
    # 交通条件未变化 → 复用原班次，没有新的候选分层/报价查询事件。
    assert view["transport"]["outbound"]["provider_mode"] == "reused"
    assert any(event["event_type"] == "reuse" for event in service.events(trip_id))
    assert sum(1 for event in service.events(trip_id) if event["event_type"] == "candidate_layers") == before
    versions = view["condition_versions"]
    assert versions["current"]["interests"] == ["博物馆"]
    assert versions["applied"]["interests"] == ["博物馆"]
    assert versions["applied_version_id"] == view["draft"]["id"]
    assert view["recalc_scope"]["transport"] is False


def test_many_condition_messages_keep_one_change_per_field(service):
    """连续补充条件不重复追加卡片，最终只保留最新值。"""
    trip_id = create_trip(service)["trip"]["id"]
    for value in ("预算3000", "预算4000", "预算5000", "酒店便宜点", "公共交通优先"):
        view = service.send_message(trip_id, value)
    fields = [change["field"] for change in view["condition_updates"]["changes"]]
    assert len(fields) == len(set(fields))
    assert view["requirements"]["budget"] == 5000
    assert view["draft"] is None


def test_collection_context_only_uses_recent_messages(service, monkeypatch):
    from tests.test_context_request import builder, build
    from app.tools.base import RunContext
    trip_id = create_trip(service)["trip"]["id"]
    service.repo.create_run("condition-context", trip_id, "offline_demo", "v2")
    for number in range(10):
        service.workflow.history.append(trip_id, kind="condition_reply", role="assistant", content={"message": str(number)})
    runtime = RunContext(service.repo, trip_id, "condition-context", settings=service.settings)
    runtime.condition_collection = True
    def forbidden(*args, **kwargs):
        raise AssertionError("collection must not summarize full history")
    monkeypatch.setattr("app.context.summary.HistoryContext.select", forbidden)
    prepared = build(builder("coordinator", runtime=runtime), {"requirements": service.view(trip_id)["requirements"],
        "user_message": "酒店便宜一点", "collection_only": True}, role="coordinator")
    assert [item["message"] for item in prepared.payload["recent_messages"]] == [str(i) for i in range(4, 10)]
    assert "_history_context" not in prepared.payload
