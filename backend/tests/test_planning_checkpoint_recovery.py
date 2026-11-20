from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.errors import ConflictError
from app.workflow.graph import TripWorkflow
from app.workflow.task_lease import LeaseLost, TaskLease, bind_lease


@pytest.fixture
def recovery():
    descriptor = {"thread_id": "trip_one", "run_id": "run_one", "prompt_version": "v2",
                  "offline": True, "interaction_id": None}
    lease = Mock()
    lease.task_id = "task_one"
    lease.effects.return_value = 7
    workflow = Mock()
    workflow.settings.prompt_version = "v2"
    workflow.settings.offline_demo = True
    snapshot = SimpleNamespace(values={"trip_id": "trip_one", "run_id": "run_one",
                                       "execution_task_id": "task_one", "effect_watermark": 7},
                               next=("planner",), tasks=[])
    workflow.graph.get_state.return_value = snapshot
    return workflow, lease, descriptor, snapshot


def test_safe_recovery_continues_graph_without_resubmitting_command(recovery):
    workflow, lease, descriptor, _ = recovery
    with bind_lease(lease):
        TripWorkflow.recover_execution(workflow, "trip_one", descriptor)
    workflow.repo.mark_run_running.assert_called_once_with("run_one")
    assert workflow._execute_graph.call_args.args[2] is None
    assert workflow._execute_graph.call_args.kwargs["recovered_snapshot"] is None


def test_uncheckpointed_effect_blocks_replay(recovery):
    workflow, lease, descriptor, _ = recovery
    lease.effects.return_value += 1
    with bind_lease(lease), pytest.raises(ConflictError) as error:
        TripWorkflow.recover_execution(workflow, "trip_one", descriptor)
    assert error.value.code == "unsafe_checkpoint"
    workflow._execute_graph.assert_not_called()
    workflow.repo.mark_run_running.assert_not_called()


def test_recovery_of_a_confirmation_gate_never_executes_the_gate_again(recovery):
    workflow, lease, descriptor, snapshot = recovery
    snapshot.next = ("proposal_gate",)
    snapshot.values["proposal_id"] = "proposal_one"
    snapshot.tasks = [SimpleNamespace(error=None, interrupts=[SimpleNamespace(
        value={"type": "proposal_confirmation", "proposal_id": "proposal_one"})])]
    lease.effects.return_value += 1
    with bind_lease(lease):
        TripWorkflow.recover_execution(workflow, "trip_one", descriptor, isolated=True)
    assert workflow._execute_graph.call_args.kwargs["recovered_snapshot"] is snapshot


def test_fenced_worker_cannot_write_or_start_another_effect():
    stop = Event()
    lease = TaskLease("unused", "task_one", 1, stop)
    connection = Mock()
    stop.set()
    with pytest.raises(LeaseLost):
        lease.guard(connection)
    with pytest.raises(LeaseLost):
        lease.effect()
    connection.execute.assert_not_called()
