from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

from app.agents.base import LLMClient
from app.agents.validator import IssuesOut
from app.config import Settings
from app.domain.models import Trip
from app.errors import AppError, ModelOutputError
from app.storage.db import Database, Repository
from app.tools.base import RunContext


class FakeModel:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def invoke(self, messages, **kwargs):
        index = min(self.calls, len(self.replies) - 1)
        self.calls += 1
        return AIMessage(content=self.replies[index])


def _client(tmp_path, replies, max_calls=16):
    settings = Settings(
        offline_demo=False,
        llm_api_key="test-key",
        llm_base_url="http://127.0.0.1:9/v1",
        max_model_calls_per_run=max_calls,
        data_dir=tmp_path,
        llm_context_window=131072,
        llm_max_output_tokens=32768,
    )
    settings.max_model_calls_per_run = max_calls
    repo = Repository(Database(settings.resolve_database_path()))
    run_id = "run_test"
    repo.create_trip(Trip(id="trip_test"))
    repo.create_run(run_id, "trip_test", "real", settings.prompt_version)
    runtime = RunContext(repo, "trip_test", run_id)
    client = LLMClient(settings, runtime)
    fake = FakeModel(replies)
    client._model = fake
    return client, fake, repo, run_id


def test_invalid_json_is_repaired_once_then_fails(tmp_path):
    client, fake, repo, run_id = _client(tmp_path, ["这不是 JSON", "仍然不是 JSON"])
    with pytest.raises(ModelOutputError):
        client.invoke_json(agent="validator", prompt_name="validator", payload={}, schema=IssuesOut)
    assert fake.calls == 2
    run = repo.get_run(run_id)
    assert run["model_calls"] == 2
    assert run["status"] == "running"


def test_valid_json_after_repair(tmp_path):
    client, fake, repo, run_id = _client(
        tmp_path, ["bad", '{"issues": []}']
    )
    result = client.invoke_json(agent="validator", prompt_name="validator", payload={}, schema=IssuesOut)
    assert result.issues == []
    assert fake.calls == 2


def test_markdown_fence_is_parsed(tmp_path):
    client, fake, _, _ = _client(
        tmp_path, ['{"issues": []}']
    )
    result = client.invoke_json(agent="validator", prompt_name="validator", payload={}, schema=IssuesOut)
    assert result.issues == []
    assert fake.calls == 1


def test_model_call_budget_is_enforced(tmp_path):
    client, fake, repo, run_id = _client(tmp_path, ['{"issues": []}'], max_calls=1)
    client.invoke_json(agent="validator", prompt_name="validator", payload={}, schema=IssuesOut)
    with pytest.raises(AppError) as exc:
        client.invoke_json(agent="validator", prompt_name="validator", payload={}, schema=IssuesOut)
    assert exc.value.code == "model_call_budget_exceeded"
    assert fake.calls == 1
