"""知识库契约：私人资料版本、检索范围、索引状态和可追溯的片段结果。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class PrivateDocumentInput(BaseModel):
    """个人通用资料的 trip_id 为空；旅行资料必须由服务端检查归属。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    title: str = Field(min_length=1, max_length=200)
    content: str = Field(min_length=1, max_length=200_000, description="纯文本，长度单位为字符")
    trip_id: str | None = Field(default=None, min_length=1, max_length=100)
    kind: str = Field(default="guide", min_length=1, max_length=40)
    source_kind: str = Field(default="paste", min_length=1, max_length=300)
    source_url: str | None = Field(default=None, max_length=2000)
    city: str | None = Field(default=None, max_length=100)
    published_at: date | None = None

    @field_validator("source_url")
    @classmethod
    def validate_source_url(cls, value: str | None) -> str | None:
        """此处只保存来源，不抓取网页；拒绝带用户信息或非 HTTP 的地址。"""
        if value:
            from urllib.parse import urlsplit
            parsed = urlsplit(value)
            if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
                raise ValueError("来源地址必须是无用户信息的 HTTP(S) URL")
        return value


class PrivateDocumentUpdate(PrivateDocumentInput):
    """完整替换正文和元数据；版本必填，归属不能通过更新转移。"""

    expected_version: int = Field(ge=1)


class KnowledgeChunk(BaseModel):
    """字符区间使用 Python 字符索引 [start,end)，对应保存后的规范化正文。"""

    id: str
    document_id: str
    document_version: int
    ordinal: int
    text: str
    heading_path: list[str] = Field(default_factory=list)
    char_start: int
    char_end: int
    page: int | None = None
    chunker_version: str = "paragraph-v1"


class KnowledgeDocument(BaseModel):
    """受权限保护的正文视图；历史版本查询仍返回当前 active_version 供调用方比较。"""

    id: str
    visibility: Literal["private", "public"]
    owner_id: str | None
    trip_id: str | None
    title: str
    kind: str
    source_kind: str
    source_url: str | None = None
    city: str | None = None
    active_version: int
    version: int
    content: str
    content_hash: str
    published_at: date | None = None
    publication_status: str
    index_status: str
    created_at: datetime
    updated_at: datetime
    chunks: list[KnowledgeChunk] = Field(default_factory=list)


class KnowledgeListItem(BaseModel):
    """列表不复制正文，避免一次列举把全部私人资料送进上下文。"""

    id: str
    title: str
    trip_id: str | None
    visibility: str
    active_version: int
    index_status: str
    city: str | None
    updated_at: datetime


class KnowledgeQuery(BaseModel):
    """查询不接收所有者；旅行专用资料必须匹配服务端已经检查归属的旅行。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    query: str = Field(max_length=4000)
    scope: Literal["public", "private", "both"] = "both"
    trip_id: str | None = Field(default=None, min_length=1, max_length=100)
    document_id: str | None = Field(default=None, min_length=1, max_length=100)
    place_id: str | None = Field(default=None, min_length=1, max_length=100)
    city: str | None = Field(default=None, min_length=1, max_length=100)
    top_k: int = Field(default=6, ge=1, le=20)


class KnowledgeHit(KnowledgeChunk):
    """分数只表示排序依据，非正确概率；时效与主张可信度分别表达。"""

    title: str
    fetched_at: datetime | None = None
    next_check_at: datetime | None = None
    visibility: Literal["private", "public"]
    source_url: str | None = None
    published_at: date | None = None
    last_checked_at: datetime | None = None
    freshness: Literal["current", "stale", "unknown"]
    citation: str
    channels: list[str]
    ranks: dict[str, int]
    score: float


class KnowledgeSearchResult(BaseModel):
    """整次查询状态，不把关键词降级或部分索引覆盖伪装成完整语义检索。"""

    mode: Literal["hybrid", "keyword_only"] = "keyword_only"
    index_coverage: Literal["complete", "partial", "unavailable"] = "unavailable"
    degraded_reason: str | None = None
    status: Literal["ok", "empty_query", "no_match"] = "ok"
    items: list[KnowledgeHit] = Field(default_factory=list)
    scanned_chunks: int = 0
    elapsed_ms: int = 0
    embedding_calls: int = 0
    embedding_fingerprint: str | None = None
