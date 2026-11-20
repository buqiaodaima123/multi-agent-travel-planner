from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from app.planning_worker import apply_command, result_state


def test_collaborative_command_runs_to_completion_in_the_worker():
    service = Mock()
    result = apply_command(service, "trip_1", "revision", {
        "request_id": "revision_1", "base_version_id": "version_1",
        "scope_day_indexes": [1], "instruction": "第二天减少步行",
    })
    trip, request = service.begin_collaboration_revision.call_args.args
    assert trip == "trip_1"
    assert request.base_version_id == "version_1"
    assert request.scope_day_indexes == [1]
    assert service.begin_collaboration_revision.call_args.kwargs == {"background": False}
    assert result is service.begin_collaboration_revision.return_value


def test_invalid_command_payload_never_reaches_service():
    service = Mock()
    with pytest.raises(ValidationError):
        apply_command(service, "trip_1", "confirm", {"action": "publish"})
    assert service.mock_calls == []


@pytest.mark.parametrize("kind,previous,result,expected", [
    ("plan", None, {"draft": {"id": "new"}, "pending_action": {"type": "plan_confirmation"}}, ("awaiting_confirmation", "new", None)),
    ("plan", "old", {"draft": {"id": "old"}, "pending_action": {"type": "blocked", "message": "交通未通过"}}, ("failed", None, "交通未通过")),
    ("plan", None, {"pending_action": {"type": "clarification"}}, ("needs_input", None, None)),
    ("message", "old", {"draft": {"id": "old"}, "pending_action": {"type": "plan_confirmation"}}, ("needs_input", None, None)),
    ("revision", None, {"status": "reviewing", "target_id": "new"}, ("awaiting_confirmation", "new", None)),
    ("revision", None, {"status": "failed", "error": "正式版本变化"}, ("failed", None, "正式版本变化")),
])
def test_worker_distinguishes_reviewable_results_from_old_candidates_and_errors(kind, previous, result, expected):
    assert result_state({"kind": kind, "previous_target_id": previous}, result) == expected
