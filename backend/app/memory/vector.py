"""记忆向量召回：可注入真实语义模型的版本化缓存。

* `Embedder` 是共用协议，提供模型空间标识 `spec` 和编码方法 `embed()`；
* `HashingEmbedder` 用于离线模式和未注入提供方的独立测试：跨进程稳定
  （用 crc32 而非内置 hash），不联网、可复现；
* `VectorCache` 只是缓存：键包含版本号，正文与状态永远以数据库记录为准。

一条硬约束：**向量索引永远不能单独决定"某条记忆存在"**。检索使用的记录列表来自
数据库，索引只提供分数。这样"删除后仍被召回""旧版本被反复使用"在结构上不可能发生。
"""

from __future__ import annotations

import math
from hashlib import sha256
from zlib import crc32

from app.memory.text import tokens
from app.retrieval.embeddings import Embedder, EmbeddingContractError, EmbeddingSpec, EmbeddingUnavailableError, validate_vector

# 高频虚词不提供区分度，参与哈希只会稀释相似度。
_STOPWORDS = frozenset({"的", "了", "和", "与", "或", "是", "在", "有", "我", "我们", "这次", "本次", "a", "an", "the", "and", "or"})


class HashingEmbedder:
    """把文本映射成固定维度、L2 归一化的向量；相同文本必然得到相同向量。"""

    def __init__(self, dim: int = 256) -> None:
        if dim < 8:
            raise ValueError("向量维度太小，无法区分词项")
        self.dim = dim

    @property
    def spec(self) -> EmbeddingSpec:
        """分词或哈希算法变更时必须升级 index_version，避免复用旧向量空间。"""
        return EmbeddingSpec(model_id="hashing-crc32", dimension=self.dim, index_version="memory-text-v1")

    def embed(self, text: str) -> tuple[float, ...]:
        vector = [0.0] * self.dim
        for token in tokens(text):
            if token in _STOPWORDS:
                continue
            hashed = crc32(token.encode("utf-8"))
            index = hashed % self.dim
            # 带符号哈希：让碰撞相互抵消而不是累加成虚假相似度
            sign = 1.0 if (hashed >> 16) & 1 else -1.0
            vector[index] += sign
        norm = math.sqrt(sum(value * value for value in vector))
        if norm == 0:
            return tuple(vector)
        return tuple(round(value / norm, 8) for value in vector)


def cosine(left: tuple[float, ...], right: tuple[float, ...]) -> float:
    """两个等长向量的余弦相似度；零向量与任何向量相似度为 0。"""
    left = validate_vector(left, len(left))
    right = validate_vector(right, len(left))
    left_norm = math.hypot(*left)
    right_norm = math.hypot(*right)
    if not math.isfinite(left_norm) or not math.isfinite(right_norm):
        raise EmbeddingContractError("Embedding 向量范数无效")
    if left_norm == 0 or right_norm == 0:
        return 0.0
    return sum((a / left_norm) * (b / right_norm) for a, b in zip(left, right))


class VectorCache:
    """按记忆 ID/版本、模型空间和文本摘要缓存向量。

    版本号进入键，意味着"内容被编辑"必须重算；删除的记录不会再被查询到，
    因此缓存里的旧向量不会复活旧记忆。`max_entries` 只是内存上限，不是一致性机制。
    """

    def __init__(self, *, dim: int = 256, max_entries: int = 4096, embedder: Embedder | None = None) -> None:
        self._embedder: Embedder = embedder if embedder is not None else HashingEmbedder(dim)
        if max_entries < 1:
            raise ValueError("向量缓存容量必须为正数")
        self._max_entries = max_entries
        self._cache: dict[tuple[str, int, EmbeddingSpec, str], tuple[float, ...]] = {}

    @property
    def spec(self) -> EmbeddingSpec:
        """每次获取当前空间，外部实现不能用同维度掩盖模型或索引版本的变化。"""
        spec = self._embedder.spec
        if not isinstance(spec, EmbeddingSpec):
            raise EmbeddingContractError("Embedding 实现缺少有效空间标识")
        return spec

    @property
    def dim(self) -> int:
        return self.spec.dimension

    def embed(self, text: str) -> tuple[float, ...]:
        """给查询文本编码（查询不缓存：它每次都不一样，缓存只会制造噪音）。"""
        spec = self.spec
        # 支持 Qwen 查询指令；正文编码走 get/get_many，不能给正文也添加查询指令。
        encode = getattr(self._embedder, "embed_query", self._embedder.embed)
        vector = validate_vector(encode(text), spec.dimension)
        if self.spec != spec:
            raise EmbeddingContractError("Embedding 编码期间模型空间发生变化")
        return vector

    def get(self, *, memory_id: str, version: int, text: str) -> tuple[float, ...] | None:
        """命中直接返回；未命中则计算并写入。计算失败返回 None，由调用方降级。"""
        # 模型、维度、索引版本和待编码文本一起进入缓存身份；不修改记录版本也不能复用错空间。
        spec = self.spec
        key = (memory_id, int(version), spec, sha256(text.encode("utf-8")).hexdigest())
        cached = self._cache.get(key)
        if cached is not None:
            return validate_vector(cached, spec.dimension)
        try:
            vector = validate_vector(self._embedder.embed(text), spec.dimension)
        except (EmbeddingContractError, EmbeddingUnavailableError):
            raise
        except Exception:  # 嵌入实现可能来自外部模型；失败必须降级而不是中断检索
            return None
        if len(self._cache) >= self._max_entries:
            # 简单淘汰：清掉最早写入的一批，避免无界增长；正确性不依赖缓存
            for stale in list(self._cache)[: max(1, self._max_entries // 4)]:
                self._cache.pop(stale, None)
        if self.spec != spec:
            raise EmbeddingContractError("Embedding 缓存写入期间模型空间发生变化")
        self._cache[key] = vector
        return vector

    def get_many(self, records: list[tuple[str, int, str]]) -> list[tuple[float, ...] | None]:
        """复用命中项，只批量编码未命中的当前版本；全部通过契约校验后才写缓存。

        批量能力是可选扩展，旧 Embedder/哈希实现仍可逐条执行。资料库应创建自己的缓存，
        不能把文档 ID 与这里的 memory_id 混用。缓存不决定记录是否存在。
        """
        batch_encode = getattr(self._embedder, "embed_many", None)
        if batch_encode is None:
            return [self.get(memory_id=mid, version=version, text=text) for mid, version, text in records]
        spec = self.spec
        keys = [(mid, int(version), spec, sha256(text.encode("utf-8")).hexdigest()) for mid, version, text in records]
        values = {key: self._cache[key] for key in keys if key in self._cache}
        missing = {key: record[2] for key, record in zip(keys, records) if key not in values}
        if missing:
            raw = batch_encode(list(missing.values()))
            if len(raw) != len(missing) or self.spec != spec:
                raise EmbeddingContractError("Embedding 批量数量或模型空间发生变化")
            encoded = {key: validate_vector(vector, spec.dimension) for key, vector in zip(missing, raw)}
            # 本轮使用局部完整结果；即使数量大于缓存容量，淘汰也不能改变本轮返回内容。
            values.update(encoded)
            for key, vector in encoded.items():
                if len(self._cache) >= self._max_entries:
                    self._cache.pop(next(iter(self._cache)), None)
                self._cache[key] = vector
        if self.spec != spec:
            raise EmbeddingContractError("Embedding 批量缓存读取期间模型空间发生变化")
        return [validate_vector(values[key], spec.dimension) for key in keys]

    def forget(self, memory_id: str) -> None:
        """记录被删除时主动清理；即使忘记调用，检索也不会返回不存在的记录。"""
        for key in [item for item in self._cache if item[0] == memory_id]:
            self._cache.pop(key, None)

    def clear(self) -> None:
        self._cache.clear()

    def __len__(self) -> int:  # 便于测试断言缓存确实在复用
        return len(self._cache)
