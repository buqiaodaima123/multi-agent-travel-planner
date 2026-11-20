from __future__ import annotations

from datetime import date

import pytest

from app.errors import ToolError
from app.domain.models import Trip
from app.storage.db import Database, Repository
from app.tools.amap import AmapClient
from app.tools.base import RunContext


def test_amap_without_key_raises():
    with pytest.raises(ToolError) as exc:
        AmapClient("")
    assert exc.value.code == "amap_not_configured"


def test_weather_out_of_forecast_range_is_unknown(monkeypatch):
    client = AmapClient("test-key")
    dates = [date(2026, 11, 6), date(2026, 11, 20)]

    def fake_request(path, params):
        return {
            "forecasts": [
                {
                    "casts": [
                        {
                            "date": "2026-11-06",
                            "dayweather": "晴",
                            "nightweather": "多云",
                            "daytemp": "24",
                            "nighttemp": "16",
                            "daywind": "东风",
                            "daypower": "2",
                        }
                    ]
                }
            ]
        }

    monkeypatch.setattr(client, "_request", fake_request)
    weather = client.weather("杭州", dates)
    assert weather[0].condition == "晴"
    assert weather[0].fact_type.value == "tool_fact"
    assert weather[1].condition == "未知"
    assert "超出当前预报范围" in weather[1].note


def test_tool_failure_recorded_as_failure(tmp_path):
    repo = Repository(Database(tmp_path / "db.sqlite"))
    repo.create_trip(Trip(id="trip_t"))
    repo.create_run("run_t", "trip_t", "offline_demo", "v2")
    runtime = RunContext(repo, "trip_t", "run_t")

    def boom():
        raise ToolError("amap_timeout", "模拟超时")

    result = runtime.tool_call("research", "amap_weather", boom, source_name="test")
    assert result.ok is False
    assert result.error_code == "amap_timeout"
    events = repo.list_events("trip_t")
    assert events[-1].event_type == "tool_call"
    assert events[-1].status == "failed"
    assert repo.get_run("run_t")["tool_calls"] == 1


def test_tool_success_is_recorded(tmp_path):
    repo = Repository(Database(tmp_path / "db.sqlite"))
    repo.create_trip(Trip(id="trip_s"))
    repo.create_run("run_s", "trip_s", "offline_demo", "v2")
    runtime = RunContext(repo, "trip_s", "run_s")
    result = runtime.tool_call("research", "demo", lambda: [1, 2, 3], source_name="test")
    assert result.ok is True
    assert result.data == [1, 2, 3]
    assert repo.list_events("trip_s")[-1].status == "ok"
    assert repo.get_run("run_s")["tool_calls"] == 1
