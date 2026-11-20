"""偏好类型的业务策略；存储层只提供事务和条件写入。

不使用模型猜测任意文本是否互相矛盾。同一属性下的不同明确限制需要用户
合并或修改；可共存的独立限制应使用独立属性，例如 transport_night_flights。
跨范围的覆盖与任务约束执行在后续检索阶段处理。
"""

from __future__ import annotations

from datetime import datetime
from typing import Iterable

from app.domain.models import MemoryStatus, MemoryStrength, PreferenceMemory
from app.errors import ConflictError


def same_applicability(left: PreferenceMemory, right: PreferenceMemory) -> bool:
    """只比较同一主体、属性和适用条件；特殊场景偏好可与全局软偏好共存。"""
    return (
        left.owner_id == right.owner_id and left.key == right.key
        and left.subject == right.subject and left.scope == right.scope
        and left.scope_value == right.scope_value and left.conditions == right.conditions
    )


def same_candidate(left: PreferenceMemory, right: PreferenceMemory) -> bool:
    """待确认去重包含约束性质与有效期，防止新要求被旧候选悄悄吞掉。"""
    return (
        same_applicability(left, right)
        and left.value.strip().casefold() == right.value.strip().casefold()
        and left.strength == right.strength and left.expires_at == right.expires_at
    )


def check_conflicts(
    candidate: PreferenceMemory, existing: Iterable[PreferenceMemory], *, at: datetime,
) -> None:
    """在写事务内执行类别规则；过期或非生效记录不阻碍新记忆生效。"""
    for record in existing:
        if record.id == candidate.id or record.status != MemoryStatus.CONFIRMED:
            continue
        if record.expires_at and record.expires_at <= at:
            continue
        if not same_applicability(record, candidate):
            continue
        details = {"existing_memory_id": record.id, "existing_version": record.version}
        if record.value.strip().casefold() == candidate.value.strip().casefold():
            raise ConflictError(
                "相同内容已经生效；如需更改限制性质或有效期，请修改原记忆",
                code="memory_duplicate", details=details,
            )
        # pace 是单值偏好。多值兴趣可以并存，但同一属性上的明确限制不能
        # 直接当成多个兼容选项；用户应确认替代或拆分为更细的独立属性。
        if candidate.key == "pace" or MemoryStrength.CONSTRAINT in (record.strength, candidate.strength):
            raise ConflictError(
                "相同条件下已有不同偏好或明确限制，请修改原记忆；独立限制请使用不同属性",
                code="memory_conflict", details=details,
            )
