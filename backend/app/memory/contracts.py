"""任务化记忆检索的输入输出契约；普通偏好预算与必须检查的限制分别表达。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal, Any

from pydantic import BaseModel, ConfigDict, Field

from app.domain.models import MemoryConditions, MemoryScope, MemoryStrength

MemoryTask = Literal["coordinator", "planner", "research", "transport", "validator", "guide_review", "lookup"]


class MemoryContext(BaseModel):
    """一次查询可证明的适用条件；空值表示未知，不能据此放宽范围。"""

    model_config = ConfigDict(extra="forbid")
    trip_id: str | None = None
    destination_city: str = ""
    conditions: MemoryConditions = Field(default_factory=MemoryConditions)
    subjects: list[str] = Field(default_factory=lambda: ["self"])
    overrides: dict[str, str] = Field(default_factory=dict)


class MemoryQuery(BaseModel):
    """所有者由 MemoryService 绑定；调用者只能指定任务和自己的旅行上下文。"""

    model_config = ConfigDict(extra="forbid")
    task: MemoryTask = "lookup"
    text: str = Field(default="", max_length=4000)
    context: MemoryContext = Field(default_factory=MemoryContext)
    keys: list[str] = Field(default_factory=list, max_length=30)
    top_k: int = Field(default=6, ge=0, le=20)
    preference_char_budget: int = Field(default=2400, ge=0, le=20000)
    # 兼容旧客户端；限制必须完整读取，此参数已弃用且不会截断任何限制。
    max_constraints: int = Field(default=12, ge=0, le=50, deprecated=True)


class MemorySource(BaseModel):
    """沿用存储记录的真实来源，不由检索模型生成引用。"""

    kind: str
    text: str
    trip_id: str | None = None
    run_id: str | None = None


class MemoryHit(BaseModel):
    """可追溯的命中或待澄清项；分数只表示本轮排序，不表示事实置信度。"""

    memory_id: str
    version: int
    key: str
    value: str
    strength: MemoryStrength
    subject: str
    scope: MemoryScope
    scope_value: str
    conditions: MemoryConditions
    source: MemorySource
    expires_at: datetime | None = None
    reasons: list[str] = Field(default_factory=list)
    score: float = 0.0


class MemoryConflict(BaseModel):
    """需用户澄清的同属性分歧；不同文本只判定为待确认，不伪称语义矛盾已证实。"""

    memory_ids: list[str]
    key: str
    current_value: str | None = None
    question: str


class MemoryExclusion(BaseModel):
    """一条被排除的记忆及原因。

    只记录"为什么没被召回"，不记录正文：诊断信息会进执行日志与前端，避免把用户
    偏好正文扩散到不需要它的地方。
    """

    memory_id: str
    key: str
    reason: Literal[
        "status",  # 非生效状态（待确认/已拒绝）或已过期
        "expired",
        "subject",  # 主体不是当前用户（例如同行者偏好）
        "scope",  # 范围与本次旅行不符（别的目的地/别的旅行）
        "conditions",  # 条件不匹配（带父母 vs 独自）
        "irrelevant",  # 与本次任务属性无关且无词面/向量相似度
        "constraint_cap",  # 兼容旧诊断值；当前不截断硬限制，此计数恒为零。
    ]


class MemoryDiagnostics(BaseModel):
    """一次检索的反事实记录：看了多少、按什么原因排除了多少、各通道命中多少。

    没有这份记录，"记忆为什么没生效"只能靠猜；有了它，同一个查询可以复现并解释。
    """

    considered: int = 0  # 进入评分的记录数（数据库预过滤之后）
    # reason -> 条数。固定键顺序便于比较两次结果；"status" 通常已在 SQL 预过滤，
    # 只有直接调用 retrieve() 并传入混合状态记录时才会非零，不要据此判断生产行为。
    excluded: dict[str, int] = Field(default_factory=dict)
    excluded_samples: list[MemoryExclusion] = Field(default_factory=list)  # 最多 5 条
    task_keys: list[str] = Field(default_factory=list)
    structured_hits: int = 0
    keyword_hits: int = 0
    vector_hits: int = 0
    vector_status: Literal["ok", "disabled", "unavailable", "invalid"] = "disabled"
    vector_error: str | None = None  # 稳定错误码，不把外部服务异常正文暴露给调用者。
    # 记录本轮模型空间，区分真实语义模型与离线哈希；提供方仅含地址指纹，不含密钥/地址。
    vector_space: dict[str, str | int] | None = None
    weights: dict[str, float] = Field(default_factory=dict)


class MemoryEffect(BaseModel):
    """一条已确认限制被确定性执行（或未执行）的结果。

    `unapplied` 不是失败，而是诚实：某些属性本版没有执行器（例如"酒店要靠近地铁"），
    绝不能因为"看起来执行了"就让用户以为约束已生效。
    """

    memory_id: str
    key: str
    value: str
    target: Literal["transport", "planner", "unapplied"] = "unapplied"
    detail: str = ""
    # 执行规则标识（avoid_night / max_transfers / allowed_modes / pace_cap / less_walking /
    # unapplied）。交通层按它把"实际排除了哪些候选"回填到对应影响点，不靠文案匹配。
    rule: str = ""
    removed: list[str] = Field(default_factory=list)
    reason: str = ""


class MemoryResult(BaseModel):
    """约束不受 Top-K 或偏好字符预算截断；候选与冲突不可当成已生效输入。"""

    task: MemoryTask
    constraints: list[MemoryHit] = Field(default_factory=list)
    preferences: list[MemoryHit] = Field(default_factory=list)
    needs_context: list[MemoryHit] = Field(default_factory=list)
    overridden: list[MemoryHit] = Field(default_factory=list)
    conflicts: list[MemoryConflict] = Field(default_factory=list)
    questions: list[str] = Field(default_factory=list)
    omitted_preferences: int = 0
    preference_char_count: int = 0
    # 兼容旧响应；硬限制完整返回，此字段恒为零。
    constraints_omitted: int = 0
    diagnostics: MemoryDiagnostics = Field(default_factory=MemoryDiagnostics)
    # 服务端检索源范围与集合指纹，用于模型发送前检测新增限制；不改变任何召回政策。
    source_snapshot: dict[str, Any] | None = None

