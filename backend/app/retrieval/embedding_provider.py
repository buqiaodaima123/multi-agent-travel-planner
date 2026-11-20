"""硅基流动 Embedding 适配器：只做文本编码，不持有记忆、资料或业务索引。

接口依据 https://api-docs.siliconflow.cn/docs/api/embeddings-post 。
记忆与 RAG 分别构造此适配器，复用协议但不共享各自的记录缓存。
"""

from __future__ import annotations

from hashlib import sha256
from time import monotonic
from typing import Sequence

import httpx

from app.config import Settings
from app.retrieval.embeddings import EmbeddingContractError, EmbeddingSpec, EmbeddingUnavailableError, validate_vector
from app.tools.execution import remaining_timeout, check_execution


class SiliconFlowEmbedder:
    """同步适配现有工作流；每次批量调用复用连接，退出即关闭，不遗留客户端资源。"""

    def __init__(self, settings: Settings, *, transport: httpx.BaseTransport | None = None) -> None:
        # 固定一次服务实例的模型配置。改 .env 后重启，不允许请求中途悄悄换模型。
        self._settings = settings.model_copy(deep=True)
        self._transport = transport  # 测试使用 MockTransport，不用伪造业务检索结果。
        self._base_url = settings.embedding_base_url.strip().rstrip("/")
        self.request_count = 0  # 只统计请求次数，不保存正文；用于独立实网验收的用量核对。

    @property
    def spec(self) -> EmbeddingSpec:
        """模型、维度、版本和部署地址共同确定向量空间，密钥轮换不改变该空间。"""
        if not self._settings.embedding_configured:
            raise EmbeddingUnavailableError("embedding_not_configured")
        return EmbeddingSpec(
            model_id=self._settings.embedding_model.strip(), dimension=self._settings.embedding_dimension,
            index_version=self._settings.embedding_index_version,
            provider_id="siliconflow:" + sha256(self._base_url.encode()).hexdigest()[:16],
        )

    def embed(self, text: str) -> tuple[float, ...]:
        """正文编码不添加查询指令；相同正文用于缓存与真实检索。"""
        return self.embed_many([text])[0]

    def embed_query(self, text: str) -> tuple[float, ...]:
        """Qwen 官方建议仅查询侧添加任务指令，资料正文保持原样。

        指令不包含用户身份或全量聊天；后续 RAG 可传入自己的查询描述。当前用通用旅行
        信息检索描述，避免把文档事实或用户偏好在编码层混为一类。
        """
        if not text.strip():
            raise EmbeddingUnavailableError("embedding_input_invalid")
        if self.spec.model_id.startswith("Qwen/Qwen3-Embedding-"):
            text = "Instruct: Retrieve travel information relevant to the query.\nQuery: " + text
        return self.embed(text)

    def embed_many(self, texts: Sequence[str]) -> list[tuple[float, ...]]:
        """分批编码冷缓存正文，按响应 index 恢复顺序；任一批失败不返回半成品。

        不重试 429/5xx，也不将失败替换成哈希或零向量。调用方会丢弃本轮向量分数，
        仍可使用数据库与关键词通道。timeout 限制每个网络阶段，deadline 阻止慢批次后
        继续发起后续请求；它不是可抢占线程的严格墙钟超时。
        """
        if not texts:
            return []
        settings = self._settings
        if settings.offline_demo:
            raise EmbeddingUnavailableError("embedding_offline")
        if not settings.embedding_configured:
            raise EmbeddingUnavailableError("embedding_not_configured")
        # 提前检查全部输入，不能先付费编码一部分，后来才发现另一个文本超限。
        if any(not isinstance(text, str) or not text.strip() or len(text) > settings.embedding_max_input_chars for text in texts):
            raise EmbeddingUnavailableError("embedding_input_invalid")
        try:
            url = httpx.URL(self._base_url)
            if url.scheme not in {"http", "https"} or not url.host or url.userinfo or url.query or url.fragment:
                raise ValueError("invalid base URL")
        except (ValueError, httpx.InvalidURL):
            raise EmbeddingUnavailableError("embedding_configuration_invalid") from None
        deadline = monotonic() + settings.embedding_timeout_seconds
        vectors: list[tuple[float, ...]] = []
        try:
            # 禁止重定向转发密钥；不读取机器代理，避免本机代理设置改变调用目标。
            with httpx.Client(transport=self._transport, trust_env=False, follow_redirects=False) as client:
                for start in range(0, len(texts), settings.embedding_batch_size):
                    remaining = min(deadline - monotonic(), remaining_timeout(settings.embedding_timeout_seconds))
                    if remaining <= 0:
                        raise EmbeddingUnavailableError("embedding_timeout")
                    batch = list(texts[start:start + settings.embedding_batch_size])
                    self.request_count += 1
                    from app.workflow.telemetry import external_call
                    with external_call("embedding", "encode", model=self.spec.model_id) as call:
                        response = client.post(
                            self._base_url + "/embeddings",
                            headers={"Authorization": "Bearer " + settings.embedding_api_key.get_secret_value().strip()},
                            json={"model": self.spec.model_id, "input": batch,
                                  "dimensions": self.spec.dimension, "encoding_format": "float"},
                            timeout=remaining,
                        )
                        check_execution()
                        if monotonic() > deadline:
                            raise EmbeddingUnavailableError("embedding_timeout")
                        if not response.is_success:
                            # 只输出稳定分类，绝不把服务端错误正文、URL 或 Authorization 写入事件。
                            code = {401: "embedding_auth_failed", 403: "embedding_auth_failed",
                                    400: "embedding_input_invalid", 422: "embedding_input_invalid",
                                    404: "embedding_configuration_invalid", 429: "embedding_rate_limited"}.get(
                                        response.status_code, "embedding_service_error" if response.status_code >= 500 else "embedding_http_error")
                            raise EmbeddingUnavailableError(code)
                        try:
                            payload = response.json()
                        except ValueError:
                            raise EmbeddingContractError("Embedding 响应不是有效 JSON") from None
                        vectors.extend(self._parse(payload, len(batch)))
                        usage = payload.get("usage")
                        tokens = usage.get("prompt_tokens") if isinstance(usage, dict) else None
                        if type(tokens) is int and tokens >= 0:
                            call.tokens = (tokens, 0)
        except httpx.TimeoutException:
            raise EmbeddingUnavailableError("embedding_timeout") from None
        except httpx.HTTPError:
            raise EmbeddingUnavailableError("embedding_unavailable") from None
        return vectors

    def _parse(self, payload: object, expected_count: int) -> list[tuple[float, ...]]:
        """严格校验返回模型、数量、索引和向量；返回顺序可能与请求顺序不同。"""
        if not isinstance(payload, dict) or payload.get("model") != self.spec.model_id:
            raise EmbeddingContractError("Embedding 返回模型与配置不一致")
        data = payload.get("data")
        if not isinstance(data, list) or len(data) != expected_count:
            raise EmbeddingContractError("Embedding 返回数量不一致")
        indexed: dict[int, tuple[float, ...]] = {}
        for item in data:
            if not isinstance(item, dict):
                raise EmbeddingContractError("Embedding 响应条目无效")
            index, raw = item.get("index"), item.get("embedding")
            if type(index) is not int or not 0 <= index < expected_count or index in indexed:
                raise EmbeddingContractError("Embedding 返回索引重复或越界")
            if not isinstance(raw, list) or any(type(value) not in (int, float) for value in raw):
                raise EmbeddingContractError("Embedding 向量必须是数值数组")
            vector = validate_vector(raw, self.spec.dimension)
            if not any(vector):
                raise EmbeddingContractError("真实 Embedding 返回了无效零向量")
            indexed[index] = vector
        return [indexed[index] for index in range(expected_count)]
