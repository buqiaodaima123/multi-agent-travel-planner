from decimal import Decimal
from threading import Event
from unittest.mock import patch

import pytest

from app.workflow.task_lease import LeaseLost, TaskLease, bind_lease
from app.workflow.telemetry import external_call


def test_cost_uses_reported_tokens_and_configured_rates_only(monkeypatch):
    monkeypatch.setenv("TRAVEL_MODEL_RATES_CNY", '{"test-model":{"input":2.5,"output":10}}')
    with bind_lease(TaskLease("unused", "task_one", 2, Event())), patch("app.workflow.telemetry.write") as write:
        with external_call("llm", "planner", model="test-model") as reported:
            reported.tokens = (4000, 1000)
        assert write.call_args.args[1][2:5] == (4000, 1000, Decimal("0.02"))
        with external_call("llm", "planner", model="test-model"):
            pass
        assert write.call_args.args[1][2:5] == (None, None, None)


def test_cancelled_vendor_call_preserves_unknown_billing():
    with bind_lease(TaskLease("unused", "task_one", 2, Event())), patch("app.workflow.telemetry.write") as write:
        with pytest.raises(LeaseLost), external_call("transport_mcp", "searchTrainTickets", credits=25):
            raise LeaseLost()
        assert write.call_args_list[0].args[1][8] == 25
        assert write.call_args.args[1][:5] == ("unknown", "LeaseLost", None, None, None)


def test_standalone_mode_without_task_does_not_open_telemetry_connection():
    with patch("app.workflow.telemetry.write") as write, external_call("amap", "/weather/weatherInfo"):
        pass
    write.assert_not_called()
