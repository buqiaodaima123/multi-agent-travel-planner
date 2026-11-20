"""从明确的旅行字段建立检索上下文，保持本次偏好与长期记录独立。"""

from __future__ import annotations

import re
from typing import Any

from app.domain.models import MemoryConditions, TripRequirements
from app.memory.contracts import MemoryContext, MemoryQuery, MemoryTask


def extract_travel_context(message: str) -> dict[str, str]:
    """离线和查询前的保守识别：忽略假设、长期习惯和否定句，不根据人数猜同行关系。"""
    if re.search(r"记住|以后|平时|通常|如果|假如", message):
        return {}
    found: dict[str, set[str]] = {"party": set(), "purpose": set()}
    patterns = {
        "party": {"solo": r"独自|一个人(?:去|出行|旅行)", "with_parents": r"带父母|和父母|跟父母",
                  "with_children": r"带孩子|带小孩|亲子", "family": r"全家|一家人", "friends": r"和朋友|跟朋友"},
        "purpose": {"business": r"出差|商务出行", "leisure": r"度假|休闲旅行"},
    }
    for clause in re.split(r"[，,。；;！!？?\n]", message):
        if re.search(r"记住|以后|平时|通常|如果|假如|不是|不带|不和|不跟|不想|不要", clause):
            continue
        for field, choices in patterns.items():
            for value, pattern in choices.items():
                if re.search(pattern, clause):
                    found[field].add(value)
    # 同一消息同时出现多个互斥场景时保持未知，由协调 Agent 澄清。
    return {field: next(iter(values)) for field, values in found.items() if len(values) == 1}


def explicit_preferences(patch: dict[str, Any]) -> dict[str, str]:
    """只从实际提交的字段生成本次覆盖项，程序默认值不算用户选择。"""
    result = dict(patch.get("preference_overrides") or {})
    if patch.get("pace") is not None:
        result["pace"] = str(getattr(patch["pace"], "value", patch["pace"]))
    if "interests" in patch and patch["interests"] is not None:
        result["interest"] = "、".join(patch["interests"])
    if "allowed_modes" in patch and patch["allowed_modes"] is not None:
        result["transport"] = "、".join(patch["allowed_modes"])
    return result


def build_query(
    req: TripRequirements, *, trip_id: str, task: MemoryTask, text: str = "", use_message_context: bool = False,
) -> MemoryQuery:
    """工作流统一建查询；更新需求后重建，暂停恢复时不复用旧命中结果。"""
    conditions = req.travel_context.model_dump()
    if use_message_context:
        conditions.update(extract_travel_context(text))
    return MemoryQuery(
        task=task, text=text[:4000],
        context=MemoryContext(
            trip_id=trip_id, destination_city=req.destination_city,
            conditions=MemoryConditions.model_validate(conditions), overrides=req.preference_overrides,
        ),
    )
