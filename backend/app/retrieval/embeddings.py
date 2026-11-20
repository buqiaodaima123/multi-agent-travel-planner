"""记忆与资料检索可共用的 Embedding 契约及向量校验，不绑定具体模型提供方。"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol, Sequence


class EmbeddingContractError(ValueError):
    """模型标识、维度、索引版本或数值无效，需要停用本轮向量通道。"""


class EmbeddingUnavailableError(RuntimeError):
    """可对外展示的稳定错误码；不携带密钥、请求文本或服务响应正文。"""

    def __init__(self, code: str = "embedding_unavailable") -> None:
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class EmbeddingSpec:
    """描述同一向量空间；维度相同也不代表两个模型的空间可以混用。"""

    model_id: str
    dimension: int
    index_version: str
    # 相同模型名可能来自不同部署；地址指纹也参与缓存身份，但不暴露原始地址。
    provider_id: str = ""

    def __post_init__(self) -> None:
        if not self.model_id.strip() or self.dimension <= 0 or not self.index_version.strip():
            raise EmbeddingContractError("Embedding 模型、维度与索引版本必须明确")


class Embedder(Protocol):
    """提供方实现此协议即可注入缓存；调用方不直接依赖外部 SDK。"""

    @property
    def spec(self) -> EmbeddingSpec:
        """返回当前模型的向量空间标识。"""
        ...

    def embed(self, text: str) -> Sequence[float]:
        """返回与 spec.dimension 一致的有限数值向量，失败应抛出异常。"""
        ...


def validate_vector(values: Sequence[float], dimension: int) -> tuple[float, ...]:
    """禁止补零、截断和 NaN/Inf；零向量允许存在，但只表示没有可用的方向信息。"""
    try:
        if len(values) != dimension or not dimension:
            raise EmbeddingContractError("Embedding 向量维度与契约不一致")
        vector = tuple(float(value) for value in values)
        if not all(math.isfinite(value) for value in vector):
            raise EmbeddingContractError("Embedding 向量包含非有限数值")
        return vector
    except (TypeError, ValueError, OverflowError) as exc:
        raise EmbeddingContractError("Embedding 向量格式或数值无效") from exc
