"""官方分词文件的实际加载、配置隔离和异常回退。"""
from hashlib import sha256

from app.config import Settings
from app.context.budget import FLASH_TOKENIZER_PATH, FLASH_TOKENIZER_SHA256, TokenCounter, resolve_budget


def settings(**overrides):
    return Settings(_env_file=None, llm_base_url="https://api.deepseek.com/v1", llm_model="deepseek-flash",
                    llm_api_key="", **overrides)


def test_bundled_official_tokenizer_counts_chinese_and_is_reused():
    config = settings()
    first = TokenCounter(config, resolve_budget(config, "coordinator"))
    second = TokenCounter(config, resolve_budget(config, "planner"))
    assert sha256(FLASH_TOKENIZER_PATH.read_bytes()).hexdigest() == FLASH_TOKENIZER_SHA256
    assert first.method == "matched_text_with_protocol_estimate" and first.reason is None
    assert first.tokenizer is second.tokenizer
    text = "下周五从北京出发去新疆，玩三天，早上五点出发，晚上十点到家。"
    assert 0 < first.content(text) < len(text.encode("utf-8")) / 2
    assert first.tokenizer_source["sha256"] == FLASH_TOKENIZER_SHA256


def test_other_provider_does_not_borrow_official_tokenizer():
    config = settings(llm_context_window=131072, llm_max_output_tokens=32768)
    config = config.model_copy(update={"llm_base_url": "https://proxy.example/v1"})
    counter = TokenCounter(config, resolve_budget(config, "coordinator"))
    assert counter.method == "conservative_bytes" and counter.tokenizer is None


def test_custom_tokenizer_remains_explicit_and_bad_builtin_falls_back(tmp_path, monkeypatch):
    config = settings(context_tokenizer_path=tmp_path / "custom.json", context_tokenizer_binding="wrong")
    counter = TokenCounter(config, resolve_budget(config, "coordinator"))
    assert counter.reason == "tokenizer_binding_mismatch"
    broken = tmp_path / "broken.json"
    broken.write_text("{}", encoding="utf-8")
    monkeypatch.setattr("app.context.budget.FLASH_TOKENIZER_PATH", broken)
    config = settings()
    counter = TokenCounter(config, resolve_budget(config, "coordinator"))
    assert counter.reason == "tokenizer_unavailable" and counter.tokenizer is None
