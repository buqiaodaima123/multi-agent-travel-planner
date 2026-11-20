from __future__ import annotations

import pytest
import os
from fastapi.testclient import TestClient

from app.api.service import TripService
from app.config import Settings, reset_settings_cache
from app.main import create_app
from app.memory.scope import reset_owner
from app.retrieval.guide_review import GuideReviewService
from app.retrieval.store import DocumentStore
from app.storage.db import Database, Repository
from app.workflow.graph import TripWorkflow


@pytest.fixture(autouse=True)
def isolate_configuration(monkeypatch):
    # 不让本机密钥、数据库路径或服务地址影响离线回归。
    monkeypatch.setitem(Settings.model_config, "env_file", None)
    # Embedding 真服务必须显式单独验收，普通回归不得读取本机密钥或向外发请求。
    for key in list(os.environ):
        if key.startswith("EMBEDDING_") or key in {"SILICONFLOW_API_KEY", "TRAVEL_EMBEDDING_PROVIDER"}:
            monkeypatch.delenv(key, raising=False)
    for key in (
        "LLM_API_KEY", "OPENAI_API_KEY", "AMAP_API_KEY", "AMAP_MAPS_API_KEY", "UNSPLASH_ACCESS_KEY",
        "TRIPMATE_MCP_URL", "TRIPMATE_MCP_TOKEN", "TRAVEL_TRIPMATE_MCP_URL",
        "TRAVEL_TRIPMATE_MCP_TOKEN", "TRAVEL_DATABASE_PATH", "TRAVEL_CHECKPOINT_PATH",
        "TRAVEL_DATA_DIR", "DATA_DIR", "TRAVEL_OFFLINE_DEMO", "OFFLINE_DEMO",
        "TRAVEL_DATABASE_URL", "TRAVEL_DATABASE_SCHEMA", "TRAVEL_CHECKPOINT_URL", "TRAVEL_CHECKPOINT_SCHEMA",
        "TRAVEL_REDIS_URL", "TRAVEL_REDIS_NAMESPACE",
        "TRIPMATE_CITY_CODES", "TRIPMATE_CONTRACTS", "TRAVEL_TRANSPORT_PROVIDER",
        "TRAVEL_TRANSPORT_MAX_QUERIES", "TRAVEL_TRANSPORT_MAX_COST_CREDITS",
        "TRAVEL_TRANSPORT_CALL_COST_CREDITS", "TRAVEL_TRANSPORT_REFRESH_SECONDS",
        "TRAVEL_TRANSPORT_MAX_SOURCE_RECORDS", "TRAVEL_MCP_MAX_TOOL_PAGES", "TRAVEL_MCP_MAX_RESPONSE_BYTES",
        "LLM_MODEL", "LLM_BASE_URL", "OPENAI_MODEL", "OPENAI_BASE_URL",
        "LLM_MODEL_ID", "TRAVEL_AUTH_MODE",
        "TRAVEL_HOTEL_QUOTES_URL", "TRAVEL_HOTEL_QUOTES_API_KEY",
        "TRAVEL_HOTEL_QUOTES_PROVIDER", "FLYAI_API_KEY",
        "TRAVEL_TRANSPORT_TOOL_TIMEOUT_SECONDS",
        "TRAVEL_TRANSPORT_LEG_TIMEOUT_SECONDS", "TRAVEL_MCP_SETUP_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(key, raising=False)
    # httpx 0.28 会把 NO_PROXY 里的 "[::1]" 解析成非法 mount（Invalid port: ':1]'），
    # 本机/CI 的代理变量不应影响离线回归，统一清空。
    for key in (
        "NO_PROXY", "no_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
        "http_proxy", "https_proxy", "all_proxy",
    ):
        monkeypatch.delenv(key, raising=False)
    # 全局设置带 lru_cache：不清缓存会让上一个用例的 prompt 版本/数据目录影响下一个。
    reset_settings_cache()
    yield
    reset_settings_cache()
    # 工作区作用域是 ContextVar：线程池复用下若不重置，会串到后续用例。
    reset_owner()


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, offline_demo=True, llm_api_key="", amap_api_key="", data_dir=tmp_path)


@pytest.fixture
def repo(settings):
    return Repository(Database(settings.resolve_database_path()))


@pytest.fixture
def store(settings, repo):
    return DocumentStore(repo, settings)


@pytest.fixture
def workflow(settings, repo, store):
    return TripWorkflow(settings, repo, store)


@pytest.fixture
def service(settings, repo, store, workflow):
    return TripService(settings, repo, store, workflow)


@pytest.fixture
def guide_service(settings, repo, store, workflow):
    return GuideReviewService(settings, repo, store, workflow)


@pytest.fixture
def client(settings):
    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client
