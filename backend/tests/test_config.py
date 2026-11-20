"""配置来源回归：项目专用聊天配置不能被其他应用的全局兼容变量覆盖。"""

from __future__ import annotations

import pytest

from app.config import Settings


LLM_FIELDS = [
    ("LLM_API_KEY", "OPENAI_API_KEY", "llm_api_key"),
    ("LLM_BASE_URL", "OPENAI_BASE_URL", "llm_base_url"),
    ("LLM_MODEL", "OPENAI_MODEL", "llm_model"),
]


@pytest.mark.parametrize("primary,alias,field", LLM_FIELDS)
def test_project_llm_dotenv_beats_global_compatibility_alias(tmp_path, monkeypatch, primary, alias, field):
    """重现本次故障：项目 .env 已填正确值，全局 OPENAI_* 仍残留旧值。"""
    env_file = tmp_path / ".env"
    env_file.write_text(f"{primary}=project-value\n", encoding="utf-8")
    monkeypatch.setenv(alias, "global-old-value")
    assert getattr(Settings(_env_file=env_file), field) == "project-value"


@pytest.mark.parametrize("primary,alias,field", LLM_FIELDS)
def test_explicit_llm_process_variable_beats_project_dotenv(tmp_path, monkeypatch, primary, alias, field):
    """部署时仍可用明确的 LLM_* 环境变量覆盖项目文件。"""
    env_file = tmp_path / ".env"
    env_file.write_text(f"{primary}=project-value\n", encoding="utf-8")
    monkeypatch.setenv(primary, "deployment-value")
    monkeypatch.setenv(alias, "global-old-value")
    assert getattr(Settings(_env_file=env_file), field) == "deployment-value"


@pytest.mark.parametrize("primary,alias,field", LLM_FIELDS)
def test_explicit_constructor_beats_all_external_sources(tmp_path, monkeypatch, primary, alias, field):
    """测试与调用方显式传入的字段值保持最高优先级。"""
    env_file = tmp_path / ".env"
    env_file.write_text(f"{primary}=project-value\n", encoding="utf-8")
    monkeypatch.setenv(primary, "deployment-value")
    monkeypatch.setenv(alias, "global-old-value")
    assert getattr(Settings(_env_file=env_file, **{field: "explicit-value"}), field) == "explicit-value"


@pytest.mark.parametrize("primary,alias,field", LLM_FIELDS)
def test_compatibility_alias_still_works_when_primary_missing(monkeypatch, primary, alias, field):
    """没有配置专用名称的旧部署继续接受 OPENAI_* 兼容名称。"""
    monkeypatch.setenv(alias, "legacy-value")
    assert getattr(Settings(_env_file=None), field) == "legacy-value"


def test_empty_project_key_does_not_borrow_global_key(tmp_path, monkeypatch):
    """显式留空意味着未配置，不能使用来源不明的全局密钥发出请求。"""
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_API_KEY=\n", encoding="utf-8")
    monkeypatch.setenv("OPENAI_API_KEY", "global-old-value")
    settings = Settings(_env_file=env_file)
    assert settings.llm_api_key == ""
    assert not settings.llm_configured


def test_later_backend_dotenv_keeps_same_name_precedence(tmp_path):
    """项目根目录与 backend 的同名配置，仍由后加载的 backend 文件覆盖。"""
    root_env = tmp_path / "root.env"
    backend_env = tmp_path / "backend.env"
    root_env.write_text("LLM_API_KEY=root-value\n", encoding="utf-8")
    backend_env.write_text("LLM_API_KEY=backend-value\n", encoding="utf-8")
    assert Settings(_env_file=(root_env, backend_env)).llm_api_key == "backend-value"
