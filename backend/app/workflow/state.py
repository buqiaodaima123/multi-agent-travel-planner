"""工作流状态。所有值必须是可序列化的 JSON 兼容对象。"""

from __future__ import annotations

from typing import Any, TypedDict


class TravelState(TypedDict, total=False):
    trip_id: str
    run_id: str
    message: str
    mode: str  # initial | message | revision
    stage: str
    requirements: dict[str, Any]
    requirements_confirmed: bool
    saved_execution: dict[str, Any] | None
    isolated_revision: bool
    execution_task_id: str | None
    effect_watermark: int
    memory_context: dict[str, Any]  # 检索快照仅供追溯；暂停恢复后必须重新查询。
    memory_effects: list[dict[str, Any]]  # 记忆限制的确定性执行结果（排除了哪些候选等）。
    deferred_revision: dict[str, Any] | None  # 记忆补问期间保留原修改范围和基准版本。

    intent: str
    questions: list[str]
    keep_stage: str
    skip_gate: bool

    base_version_id: str | None
    scope: list[int]
    instruction: str
    revision: dict[str, Any] | None

    evidence: list[dict[str, Any]]
    pois: list[dict[str, Any]]
    restaurants: list[dict[str, Any]]
    hotels: list[dict[str, Any]]
    weather: list[dict[str, Any]]
    routes: dict[str, Any]
    research_warnings: list[str]
    research_failures: list[dict[str, Any]]

    outbound: dict[str, Any] | None
    inbound: dict[str, Any] | None
    transport_plans: dict[str, Any]
    requires_hotel_quote: bool
    transport_warnings: list[str]
    transport_refresh_required: bool  # 报价变化后回到规划/核验，旧确认不批准新价格。
    windows: dict[str, list[str]]

    days: list[dict[str, Any]]
    budget: dict[str, Any]
    summary: str
    generation_mode: str
    planner_warnings: list[str]
    issues: list[dict[str, Any]]
    repair_issues: list[dict[str, Any]]
    repair_count: int
    # 返工路由与已尝试的问题指纹：同一问题没有变化时不再重复生成。
    repair_target: str
    repair_scope: list[int]
    repair_base_days: list[dict[str, Any]]
    budget_react: dict[str, Any]
    initial_hotel_quote: dict[str, Any] | None
    repair_fingerprints: list[list[str]]
    needs_repair: bool
    unresolved: bool
    draft_version_id: str | None
    draft_edit: bool  # 草案局部修改复用范围核验，结果仍是待接受草案。
    draft_requirements_changed: bool
    proposal_id: str | None

    memory_id: str | None
    outcome: dict[str, Any]
    error: str | None
    error_code: str | None
