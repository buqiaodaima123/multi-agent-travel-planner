from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from app.errors import ConflictError
from tests.test_java_publication import command, prepared_draft


def test_two_concurrent_revisions_have_separate_checkpoints_and_publish_once(service, monkeypatch):
    trip_id, bridge, receipt = prepared_draft(service)
    initial = command(receipt)
    bridge.project(trip_id, initial)
    base = initial.version
    before = service.repo.require_trip(trip_id)
    conditions = service.repo.get_condition_state(trip_id)
    checkpoint = service.workflow.graph.get_state(service.workflow._config(trip_id)).config
    both_started = Barrier(2, timeout=15)
    graph = service.workflow.graph
    invoke = graph.invoke
    first_session, second_session, rebase_session = ["task_" + digit * 32 for digit in "abc"]

    def simultaneous(graph_input, config, *args, **kwargs):
        if config["configurable"]["thread_id"] in {first_session, second_session}:
            both_started.wait()
        return invoke(graph_input, config, *args, **kwargs)

    monkeypatch.setattr(graph, "invoke", simultaneous)
    with ThreadPoolExecutor(max_workers=2) as pool:
        tasks = [pool.submit(service.workflow.start_isolated_revision, trip_id, base.id, [day], text, session)
                 for day, text, session in [(1, "第二天安排室内活动", first_session),
                                            (2, "第三天减少步行", second_session)]]
        first, second = [task.result(timeout=90) for task in tasks]

    assert first["target_id"] != second["target_id"]
    assert service.repo.require_trip(trip_id) == before
    assert service.repo.get_condition_state(trip_id) == conditions
    assert graph.get_state(service.workflow._config(trip_id)).config == checkpoint
    assert service.view(trip_id)["proposals"] == []
    for result, day in [(first, 1), (second, 2)]:
        proposal = service.repo.get_proposal(result["target_id"])
        assert proposal.scope_day_indexes == [day]
        assert proposal.base_version_id == base.id and proposal.collaboration_session_id == result["session_id"]
    with pytest.raises(ConflictError):
        bridge.prepare(trip_id, first["target_id"], second_session)
    with pytest.raises(ConflictError):
        bridge.prepare(trip_id, first["target_id"])

    accepted = bridge.prepare(trip_id, first["target_id"], first_session)
    updated = command(accepted, "pub_first_revision")
    bridge.project(trip_id, updated)
    bridge.project(trip_id, updated)
    assert all(base.days[day] == updated.version.days[day] for day in (0, 2))
    assert service.workflow.get_pending(trip_id) is None
    assert service.workflow.get_state(trip_id)["outcome"]["version_id"] == updated.version.id
    with pytest.raises(ConflictError, match="旧版本"):
        bridge.prepare(trip_id, second["target_id"], second_session)

    rebased = service.workflow.start_isolated_revision(trip_id, updated.version.id, [2], "第三天减少步行", rebase_session)
    assert rebased["target_id"] != second["target_id"]
    assert rebased["base_version_id"] == updated.version.id
    receipt = bridge.prepare(trip_id, rebased["target_id"], rebase_session)
    final = command(receipt, "pub_rebased_revision")
    bridge.project(trip_id, final)
    assert updated.version.days[:2] == final.version.days[:2]
