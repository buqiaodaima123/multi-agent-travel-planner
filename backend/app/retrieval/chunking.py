"""结构感知的文本切块；每个片段必须能用原文字符区间逐字还原。"""

from __future__ import annotations

import re

from app.retrieval.contracts import KnowledgeChunk

CHUNK_SIZE = 600
CHUNK_OVERLAP = 80
CHUNKER_VERSION = "paragraph-v1"


def normalize_content(content: str) -> str:
    """只规范化换行和首尾空白；保存这一正文后再计算引用位置。"""
    return content.replace("\r\n", "\n").replace("\r", "\n").strip()


def chunk_document(document_id: str, version: int, content: str) -> list[KnowledgeChunk]:
    """优先在标题、段落和句末切分，过长段落使用有界重叠。

    不使用 strip 后仍沿用旧区间的做法：起止空白通过移动索引移除，保证
    content[char_start:char_end] 与 text 完全相同。版本加入 ID，旧引用不会
    被新正文的同序号片段冒名替换。分页符不跨页切块。
    """
    headings = list(re.finditer(r"(?m)^(#{1,6})\s+([^\n]+)", content))
    boundaries = {m.end() for m in re.finditer(r"\n\s*\n|[。！？!?](?:\s|$)|\n", content)}
    boundaries.update(m.start() for m in headings)
    chunks: list[KnowledgeChunk] = []
    pos = 0
    while pos < len(content):
        while pos < len(content) and content[pos].isspace():
            pos += 1
        if pos >= len(content):
            break
        end = min(pos + CHUNK_SIZE, len(content))
        page_break = content.find("\f", pos, end)
        if page_break >= 0:
            end = page_break
        elif end < len(content):
            cuts = [cut for cut in boundaries if pos + CHUNK_SIZE // 2 <= cut <= end]
            if cuts:
                end = max(cuts)
        trimmed_end = end
        while trimmed_end > pos and content[trimmed_end - 1].isspace():
            trimmed_end -= 1
        path: list[str] = []
        for heading in headings:
            if heading.start() > pos:
                break
            level = len(heading.group(1))
            path = path[:level - 1] + [heading.group(2).strip()]
        ordinal = len(chunks)
        chunks.append(KnowledgeChunk(
            id=f"{document_id}_v{version}_c{ordinal + 1}", document_id=document_id,
            document_version=version, ordinal=ordinal, text=content[pos:trimmed_end],
            heading_path=path, char_start=pos, char_end=trimmed_end,
            page=content.count("\f", 0, pos) + 1 if "\f" in content else None,
            chunker_version=CHUNKER_VERSION,
        ))
        if end >= len(content):
            break
        # 明确分页或标题边界不重叠，避免把上一章节的尾部贴到下一章节标题之前。
        if page_break >= 0 or any(h.start() == end for h in headings):
            pos = end + (1 if page_break >= 0 else 0)
        else:
            pos = max(end - CHUNK_OVERLAP, pos + 1)
    return chunks
