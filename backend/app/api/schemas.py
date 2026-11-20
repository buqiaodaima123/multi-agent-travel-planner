"""API 请求模型。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import MemoryConditions, MemoryScope, MemoryStrength
from app.memory.contracts import MemoryTask


class MemorySearchRequest(BaseModel):
    """只读检索使用已保存的旅行条件，客户端不能指定 owner 或伪造适用主体。"""

    model_config = ConfigDict(extra="forbid")
    trip_id: str
    task: MemoryTask = "lookup"
    query: str = Field(default="", max_length=4000)
    keys: list[str] = Field(default_factory=list, max_length=30)
    top_k: int = Field(default=6, ge=0, le=20)
    preference_char_budget: int = Field(default=2400, ge=0, le=20000)
    # 兼容旧客户端，已弃用；无论给何值，都不会省略适用的硬限制。
    max_constraints: int = Field(default=12, ge=0, le=50, deprecated=True)


class CreateTripRequest(BaseModel):
    message: str = ""
    requirements: dict[str, Any] = Field(default_factory=dict)
    title: str | None = None


class MessageRequest(BaseModel):
    message: str


class RespondRequest(BaseModel):
    action: Literal["confirm", "accept", "cancel", "edit"]
    requirements_patch: dict[str, Any] = Field(default_factory=dict)


class TripSaveRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: str = Field(min_length=1, max_length=100)
    base_version_id: str | None = None


class CollaborationRevisionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    request_id: str = Field(min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    base_version_id: str = Field(min_length=1, max_length=100)
    scope_day_indexes: list[int] = Field(min_length=1, max_length=31)
    instruction: str = Field(min_length=1, max_length=500)


class TripExportRequest(BaseModel):
    """导出用户当前看到的版本或提案；目标 ID 防止误导出后台已替换的方案。"""

    model_config = ConfigDict(extra="forbid")
    format: Literal["pdf", "png"]
    target_id: str = Field(min_length=1, max_length=100)


class DayEditItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str | None = None
    poi_evidence_id: str | None = None
    start: datetime
    end: datetime
    title: str | None = Field(default=None, min_length=1, max_length=200)
    cost: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class DayEditRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    target_id: str
    day_index: int = Field(ge=0)
    items: list[DayEditItem] = Field(max_length=60)


class DocumentCreateRequest(BaseModel):
    title: str = "用户攻略"
    content: str
    kind: str = "guide"
    source: str = "paste"
    published_at: date | None = None


class MemoryCreateRequest(BaseModel):
    """长期偏好输入；owner_id、状态、版本和来源类型均由服务端确定。"""

    model_config = ConfigDict(extra="forbid")
    key: str = Field(min_length=1, max_length=64)
    value: str = Field(min_length=1, max_length=500)
    source_text: str = ""
    trip_id: str | None = None
    subject: str = "self"
    scope: MemoryScope = MemoryScope.GLOBAL
    scope_value: str = ""
    conditions: MemoryConditions = Field(default_factory=MemoryConditions)
    strength: MemoryStrength = MemoryStrength.PREFERENCE
    expires_at: datetime | None = None


class MemoryUpdateRequest(BaseModel):
    """用户编辑需要提交读取时的版本；只更新明确传入的字段。"""

    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(ge=1)
    key: str | None = None
    value: str | None = None
    subject: str | None = None
    scope: MemoryScope | None = None
    scope_value: str | None = None
    conditions: MemoryConditions | None = None
    strength: MemoryStrength | None = None
    expires_at: datetime | None = None

class RequirementsUpdateRequest(BaseModel):
    requirements: dict[str, Any] = Field(default_factory=dict)
    continue_run: bool = False
