"""跨文档统一 BM25 与名次融合；纯函数方便用相同候选集比较三种检索方式。"""

from __future__ import annotations

from collections import Counter
import math
import re


def tokenize(text: str) -> list[str]:
    """连续中文使用二元词项，独立单字保留；避免任意共享单字导致大量误召回。"""
    result = re.findall(r"[a-z0-9]+", text.lower())
    for run in re.findall(r"[\u4e00-\u9fff]+", text):
        result.extend([run] if len(run) == 1 else [run[i:i + 2] for i in range(len(run) - 1)])
    return result


def bm25(texts: list[str], query: str) -> tuple[dict[int, float], dict[int, float]]:
    """在权限过滤后的整个语料上计算词频；coverage 是查询词项覆盖率，非准确概率。"""
    terms = set(tokenize(query))
    if not texts or not terms:
        return {}, {}
    counts = [Counter(tokenize(text)) for text in texts]
    lengths = [sum(count.values()) for count in counts]
    avg = sum(lengths) / max(1, len(lengths))
    df = Counter(term for count in counts for term in count)
    scores, coverage = {}, {}
    for index, count in enumerate(counts):
        overlap = terms & count.keys()
        if not overlap:
            continue
        scores[index] = sum(
            math.log(1 + (len(counts) - df[term] + 0.5) / (df[term] + 0.5))
            * count[term] * 2.5 / (count[term] + 1.5 * (0.25 + 0.75 * lengths[index] / max(1, avg)))
            for term in overlap
        )
        coverage[index] = len(overlap) / len(terms)
    return scores, coverage


def cosine(left, right) -> float:
    """输入已通过维度和数值检查；零查询表示没有可用语义方向。"""
    divisor = math.sqrt(sum(v * v for v in left) * sum(v * v for v in right))
    return sum(a * b for a, b in zip(left, right)) / divisor if divisor else 0.0


def has_body_support(title: str, text: str, query: str) -> bool:
    """检索具体问题时，不能仅凭文档标题中的机构名称宣称正文支持该问题。

    纯标题/主题查询允许定位文档；问题还包含其他词项时，至少需要一个非标题
    词项在正文出现。此检查只约束关键词通道，语义通道仍使用独立校准的门槛。
    """
    additional = set(tokenize(query)) - set(tokenize(title))
    return not additional or bool(additional & set(tokenize(text)))


def rrf(rankings: dict[str, list[int]], constant: int) -> tuple[dict[int, float], dict[int, dict[str, int]]]:
    """按每路名次融合，避免把 BM25 分数与余弦相似度直接相加。"""
    scores, ranks = {}, {}
    for channel, ordered in rankings.items():
        for rank, index in enumerate(ordered, 1):
            scores[index] = scores.get(index, 0.0) + 1 / (constant + rank)
            ranks.setdefault(index, {})[channel] = rank
    return scores, ranks
