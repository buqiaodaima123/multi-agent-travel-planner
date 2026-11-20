"""阶段 4.1 的协议与业务接线回归；MockTransport 不代表真实模型语义质量。"""

from __future__ import annotations

import json

import httpx
import pytest

from app.config import Settings
from app.memory import MemoryService
from app.memory.contracts import MemoryQuery
from app.memory.vector import VectorCache
from app.retrieval.embedding_provider import SiliconFlowEmbedder
from app.retrieval.embeddings import EmbeddingContractError, EmbeddingUnavailableError


def configured(**overrides):
    """只有假密钥；以 2 维小向量测试协议，生产模板仍为用户选定的 4096 维模型。"""
    values = dict(_env_file=None, offline_demo=False, embedding_api_key="test-secret", embedding_dimension=2)
    return Settings(**(values | overrides))


def payload(vectors, *, model="Qwen/Qwen3-Embedding-8B"):
    """构造真实接口格式的响应；各测试只修改所关注的异常字段。"""
    return {"model": model, "data": [{"index": index, "embedding": vector} for index, vector in enumerate(vectors)]}


def test_batch_request_and_response_order():
    """批量拆分、超时、模型参数及 index 重排都在 HTTP 边界验证。"""
    requests = []

    def handle(request):
        body = json.loads(request.content)
        requests.append(body)
        assert str(request.url) == "https://api.siliconflow.cn/v1/embeddings"
        assert request.headers["Authorization"] == "Bearer test-secret"
        assert 0 < request.extensions["timeout"]["read"] <= 10
        assert body["model"] == "Qwen/Qwen3-Embedding-8B"
        assert body["dimensions"] == 2 and body["encoding_format"] == "float"
        result = payload([[float(text), 1.0] for text in body["input"]])
        result["data"].reverse()
        return httpx.Response(200, json=result)

    encoder = SiliconFlowEmbedder(configured(embedding_batch_size=2), transport=httpx.MockTransport(handle))
    assert encoder.embed_many(["1", "2", "3"]) == [(1.0, 1.0), (2.0, 1.0), (3.0, 1.0)]
    assert [item["input"] for item in requests] == [["1", "2"], ["3"]]


@pytest.mark.parametrize("kind", ["model", "missing", "duplicate", "index", "dimension", "nan", "zero", "string", "json"])
def test_invalid_response_rejected_without_fake_vector(kind):
    """同维度错误模型、错序映射、缺向量与非数值不得转成成功或零向量。"""
    result = payload([[1.0, 0.0], [0.0, 1.0]])
    if kind == "model":
        result["model"] = "another-model"
    elif kind == "missing":
        result["data"].pop()
    elif kind == "duplicate":
        result["data"][1]["index"] = 0
    elif kind == "index":
        result["data"][0]["index"] = 99
    elif kind in {"dimension", "nan", "zero", "string"}:
        result["data"][0]["embedding"] = {"dimension": [1], "nan": [float("nan"), 1],
                                           "zero": [0, 0], "string": ["1", "0"]}[kind]
    response = "invalid json" if kind == "json" else json.dumps(result)
    encoder = SiliconFlowEmbedder(configured(), transport=httpx.MockTransport(lambda request: httpx.Response(200, text=response)))
    with pytest.raises(EmbeddingContractError):
        encoder.embed_many(["a", "b"])


@pytest.mark.parametrize("status,code", [(401, "embedding_auth_failed"), (403, "embedding_auth_failed"),
                                        (429, "embedding_rate_limited"), (503, "embedding_service_error"),
                                        (302, "embedding_http_error")])
def test_http_failures_are_sanitized_and_not_retried(status, code):
    """外部错误只保留分类，不泄露服务端回显的文本/密钥，也不重复收费请求。"""
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(status, text="secret echo: test-secret", headers={"Location": "https://other.invalid"})

    encoder = SiliconFlowEmbedder(configured(), transport=httpx.MockTransport(handle))
    with pytest.raises(EmbeddingUnavailableError) as error:
        encoder.embed("文本")
    assert error.value.code == code and str(error.value) == code
    assert len(calls) == 1


def test_timeout_reaches_memory_diagnostics_and_keeps_constraints(repo, monkeypatch):
    """外部超时不得中断检索，硬约束和关键词仍完整返回。"""
    def timeout(request):
        raise httpx.ReadTimeout("may contain secret", request=request)

    encoder = SiliconFlowEmbedder(configured(), transport=httpx.MockTransport(timeout))
    monkeypatch.setattr("app.memory.manager.SiliconFlowEmbedder", lambda settings: encoder)
    service = MemoryService(repo, settings=configured())
    record = service.save_direct(key="transport", value="不坐飞机", strength="constraint", source_text="", trip_id=None)
    result = service.search(MemoryQuery(task="planner", text="飞机"))
    assert [hit.memory_id for hit in result.constraints] == [record.id]
    assert result.diagnostics.keyword_hits == 1
    assert result.diagnostics.vector_status == "unavailable"
    assert result.diagnostics.vector_error == "embedding_timeout"
    assert result.diagnostics.vector_hits == 0


@pytest.mark.parametrize("overrides,code", [({"embedding_api_key": ""}, "embedding_not_configured"),
                                          ({"offline_demo": True}, "embedding_offline"),
                                          ({"embedding_base_url": "file:///tmp/test"}, "embedding_configuration_invalid")])
def test_missing_configuration_and_offline_never_send(overrides, code):
    """错误配置不能触发请求；即使绕过工厂直接构造，离线开关也阻止联网。"""
    def unexpected(request):
        pytest.fail("unexpected network request")

    encoder = SiliconFlowEmbedder(configured(**overrides), transport=httpx.MockTransport(unexpected))
    with pytest.raises(EmbeddingUnavailableError, match=code):
        encoder.embed("文本")


@pytest.mark.parametrize("text", ["", "  ", "x" * 101])
def test_input_is_rejected_not_truncated(text):
    """空白或过长输入在请求前失败，不用静默裁剪改变语义。"""
    encoder = SiliconFlowEmbedder(configured(embedding_max_input_chars=100),
                                 transport=httpx.MockTransport(lambda request: pytest.fail("unexpected request")))
    with pytest.raises(EmbeddingUnavailableError, match="embedding_input_invalid"):
        encoder.embed(text)


def test_service_selects_provider_and_no_key_is_visible_degradation(repo):
    """真实模式默认 Qwen；无 Key 时关键词可用；离线模式与显式 hashing 仍完全本地。"""
    for settings, expected in [(configured(offline_demo=True), "hashing-crc32"),
                               (configured(embedding_provider="hashing"), "hashing-crc32"),
                               (configured(), "Qwen/Qwen3-Embedding-8B")]:
        service = MemoryService(repo, settings=settings)
        assert service.vectors.spec.model_id == expected
    assert MemoryService(repo, settings=configured(memory_vector_enabled=False)).vectors is None
    service = MemoryService(repo, settings=configured(embedding_api_key=""))
    service.save_direct(key="custom", value="夜间", source_text="", trip_id=None)
    result = service.search(MemoryQuery(text="夜间"))
    assert result.preferences and result.diagnostics.vector_error == "embedding_not_configured"
    assert "test-secret" not in repr(configured()) + json.dumps(configured().public_config())


def test_query_instruction_and_batch_cache_in_real_service_path(repo, monkeypatch):
    """假响应只验证远端向量确实参与排序；语义效果交给 embedding_check 实网验收。"""
    requests = []

    def handle(request):
        texts = json.loads(request.content)["input"]
        requests.append(texts)
        # 查询与目标具有相同方向；这些是协议夹具，不能作为真实同义召回证据。
        vectors = [[1.0, 0.0] if text.startswith("Instruct:") or "星空" in text else [0.0, 1.0] for text in texts]
        return httpx.Response(200, json=payload(vectors))

    encoder = SiliconFlowEmbedder(configured(), transport=httpx.MockTransport(handle))
    monkeypatch.setattr("app.memory.manager.SiliconFlowEmbedder", lambda settings: encoder)
    service = MemoryService(repo, settings=configured())
    target = service.save_direct(key="custom", value="星空", source_text="", trip_id=None)
    service.save_direct(key="custom", value="都市", source_text="", trip_id=None)
    for _ in range(2):
        result = service.search(MemoryQuery(text="银河", top_k=1))
        assert result.diagnostics.keyword_hits == result.diagnostics.structured_hits == 0
        assert result.preferences[0].memory_id == target.id
        assert result.diagnostics.vector_status == "ok"
        assert result.diagnostics.vector_space["model_id"] == "Qwen/Qwen3-Embedding-8B"
    assert len(requests) == 3  # 两个查询请求 + 一次冷正文批量请求。
    assert requests[0][0].startswith("Instruct:")
    assert len(requests[1]) == 2 and all(not text.startswith("Instruct:") for text in requests[1])
    assert len(service.vectors) == 2


def test_partial_batch_failure_does_not_populate_cache():
    """第二批失败时第一批结果也不写入缓存，避免半轮成功掩盖故障。"""
    calls = []

    def handle(request):
        calls.append(request)
        return httpx.Response(200, json=payload([[1.0, 0.0]])) if len(calls) == 1 else httpx.Response(503)

    encoder = SiliconFlowEmbedder(configured(embedding_batch_size=1), transport=httpx.MockTransport(handle))
    cache = VectorCache(embedder=encoder)
    with pytest.raises(EmbeddingUnavailableError):
        cache.get_many([("a", 1, "正文一"), ("b", 1, "正文二")])
    assert len(cache) == 0


@pytest.mark.parametrize("change", ["endpoint", "model", "dimension", "index"])
def test_provider_space_changes_invalidate_cached_vectors(change):
    """同名不同部署也不共用空间；模型/维度/版本变化同样必须重算。"""
    def handle(request):
        body = json.loads(request.content)
        return httpx.Response(200, json=payload([[1.0] * body["dimensions"]], model=body["model"]))

    settings = configured()
    transport = httpx.MockTransport(handle)
    first = SiliconFlowEmbedder(settings, transport=transport)
    changed = {"endpoint": {"embedding_base_url": "https://other.invalid/v1"},
               "model": {"embedding_model": "another-model"}, "dimension": {"embedding_dimension": 3},
               "index": {"embedding_index_version": "v2"}}[change]
    second = SiliconFlowEmbedder(configured(**changed), transport=transport)
    cache = VectorCache(embedder=first)
    cache.get_many([("id", 1, "正文")])
    cache._embedder = second
    cache.get_many([("id", 1, "正文")])
    assert first.spec != second.spec and len(cache) == 2


def test_batch_deadline_stops_later_requests(monkeypatch):
    """一次慢响应耗尽批量预算后，不能再为余下正文发起新请求。"""
    clock, calls = [0.0], []
    monkeypatch.setattr("app.retrieval.embedding_provider.monotonic", lambda: clock[0])

    def slow(request):
        calls.append(request)
        clock[0] = 6.0
        return httpx.Response(200, json=payload([[1.0, 0.0]]))

    encoder = SiliconFlowEmbedder(configured(embedding_timeout_seconds=5, embedding_batch_size=1),
                                 transport=httpx.MockTransport(slow))
    with pytest.raises(EmbeddingUnavailableError, match="embedding_timeout"):
        encoder.embed_many(["a", "b"])
    assert len(calls) == 1


def test_network_error_is_sanitized():
    """连接异常也不能把包含内部地址或敏感内容的原异常转交到检索诊断。"""
    def disconnected(request):
        raise httpx.ConnectError("secret internal details", request=request)

    encoder = SiliconFlowEmbedder(configured(), transport=httpx.MockTransport(disconnected))
    with pytest.raises(EmbeddingUnavailableError, match="^embedding_unavailable$"):
        encoder.embed("文本")


def test_edit_and_delete_use_only_current_database_records(repo, monkeypatch):
    """批量缓存不绕开生命周期：编辑重算，删除后连文本都不再提交到向量服务。"""
    requests = []

    def handle(request):
        texts = json.loads(request.content)["input"]
        requests.extend(texts)
        return httpx.Response(200, json=payload([[1.0, 0.0] for _ in texts]))

    encoder = SiliconFlowEmbedder(configured(), transport=httpx.MockTransport(handle))
    monkeypatch.setattr("app.memory.manager.SiliconFlowEmbedder", lambda settings: encoder)
    service = MemoryService(repo, settings=configured())
    old = service.save_direct(key="custom", value="旧偏好", source_text="", trip_id=None)
    service.search(MemoryQuery(text="偏好"))
    new = service.update(old.id, expected_version=old.version, value="新偏好")
    requests.clear()
    result = service.search(MemoryQuery(text="偏好"))
    assert result.preferences[0].version == new.version
    assert any("新偏好" in text for text in requests) and not any("旧偏好" in text for text in requests)
    service.delete(new.id, expected_version=new.version)
    requests.clear()
    assert service.search(MemoryQuery(text="偏好")).preferences == []
    assert requests == [] and len(service.vectors) == 0


def test_live_check_refuses_hashing_or_missing_key(capsys):
    """实网验收命令缺配置返回未执行，不能用离线结果冒充语义模型通过。"""
    from scripts.embedding_check import run_checks
    assert run_checks(configured(offline_demo=True)) == 2
    assert run_checks(configured(embedding_api_key="")) == 2
    assert "未执行" in capsys.readouterr().out
