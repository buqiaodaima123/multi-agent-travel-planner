"""记忆检索共用的分词。

单独成模块的原因：BM25 与向量两路召回必须使用**同一套词项**，否则两路分数的量纲
与语义不一致，融合就没有意义；同时避免 `retrieval` 与 `vector` 互相导入。

中文按相邻双字切分（单字噪声大、且中文词边界不可靠），英文/数字按完整词切分。
"""

from __future__ import annotations

import re

CJK = r"\u4e00-\u9fff"
_WORD_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(rf"[{CJK}]+")


def tokens(text: str) -> list[str]:
    """返回可比较的词项列表；顺序稳定（先英文词后中文二元组，均按出现顺序）。"""
    lowered = (text or "").casefold()
    result = _WORD_RE.findall(lowered)
    for run in _CJK_RUN_RE.findall(lowered):
        result.extend(run[index : index + 2] for index in range(len(run) - 1))
    return result
