"""检索排序：显式权重、可配置、可复现。

之前的分数是 `(1.0 if 结构化命中 else 0) + bm25/(1+bm25)`，问题是：

* 两个通道的权重是隐式的，调参只能改代码，且无法解释"为什么 A 排在 B 前面"；
* 新增向量通道后，三路分数必须可比，否则融合没有意义。

检索先做单值覆盖，再对剩余普通偏好排序：

1. **适用范围先于相关性**：`trip > destination > global`，同一属性越具体越优先。
   这是单值偏好的业务规则，用于解决同属性的范围覆盖。
2. **相关度决定剩余偏好的顺序**：结构化命中、BM25、向量三路加权求和，范围与文本用于稳定排序。

为什么用加权和而不是 RRF：三路通道的**可信度不同**（结构化命中是确定事实，BM25 是
词面证据，向量只是模糊召回），RRF 只使用排名、看不到这个差别；加权和可以显式表达
"结构化命中几乎决定结果，向量只做加分"。权重集中在 `RankingWeights`，便于评测时扫参。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class RankingWeights:
    """三路召回的权重；数值本身来自离线评测的默认取值，不是"真理"。"""

    structured: float = 1.0  # 任务属性命中：确定事实，权重最高
    keyword: float = 0.6  # BM25 归一后加分
    vector: float = 0.4  # 余弦相似度加分（只在 >= 0 时生效）

    def as_dict(self) -> dict[str, float]:
        """给诊断信息用；固定键顺序保证序列化稳定。"""
        return {"structured": self.structured, "keyword": self.keyword, "vector": self.vector}


@dataclass(frozen=True)
class Ranker:
    """一次检索要用的排序配置（权重与向量开关，硬限制不参与裁剪）。

    做成不可变对象是为了让"同一查询两次结果完全一致"成为可断言的性质：
    排序只依赖这个对象与记录本身，不读全局可变状态。
    """

    weights: RankingWeights = RankingWeights()
    vector_enabled: bool = True
    vector_dim: int = 256

    @classmethod
    def from_settings(cls, settings) -> "Ranker":
        """从应用配置构造；缺字段时回退默认值，便于测试只覆盖关心的项。"""
        return cls(
            weights=RankingWeights(
                structured=float(getattr(settings, "memory_rank_structured", 1.0)),
                keyword=float(getattr(settings, "memory_rank_keyword", 0.6)),
                vector=float(getattr(settings, "memory_rank_vector", 0.4)),
            ),
            vector_enabled=bool(getattr(settings, "memory_vector_enabled", True)),
            vector_dim=int(getattr(settings, "memory_vector_dim", 256)),
        )

    def score(self, *, structured: bool, keyword: float, vector: float) -> float:
        """三路分数融合；keyword/vector 先各自收敛到 [0,1]，避免量纲互相压制。"""
        keyword_part = keyword / (1 + keyword) if keyword > 0 else 0.0
        vector_part = max(0.0, min(1.0, vector))
        return round(
            self.weights.structured * (1.0 if structured else 0.0)
            + self.weights.keyword * keyword_part
            + self.weights.vector * vector_part,
            6,
        )


DEFAULT_RANKER = Ranker()
