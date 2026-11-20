"""记忆检索金标准集（阶段 3.3）。

为什么需要它："同义表达能召回""无关内容不硬塞"是**指标**，不是感觉。没有固定用例，
任何"优化"（改权重、加向量、换同义词表）都无法判断是变好还是变坏。

每条用例独立建库、独立保存记忆，只断言三件事：

1. 应当命中的记录确实出现在对应通路（preferences / constraints / needs_context / overridden）；
2. 明确列在 `forbid` 里的记录**绝不能**出现（误注入为零容忍）；
3. 需要澄清时必须有 questions，不需要时不能多问。

`ref` 是稳定的用例内标识；运行时会映射成随机 memory_id，避免测试依赖 id 生成。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

CASES: list[dict[str, Any]] = [
    # ---------------- 按角色分配 ----------------
    {
        "id": "planner_sees_pace",
        "task": "planner",
        "memories": [{"ref": "m1", "key": "pace", "value": "relaxed"}],
        "expect": {"preferences": ["m1"]},
    },
    {
        "id": "transport_ignores_pace",
        "task": "transport",
        "memories": [
            {"ref": "m1", "key": "transport", "value": "少换乘"},
            {"ref": "forbidden", "key": "pace", "value": "relaxed"},
        ],
        "expect": {"preferences": ["m1"]},
        "forbid": ["forbidden"],
    },
    {
        "id": "guide_review_sees_diet",
        "task": "guide_review",
        "memories": [
            {"ref": "m1", "key": "diet", "value": "不吃辣"},
            {"ref": "forbidden", "key": "hotel_area", "value": "西湖边"},
        ],
        "expect": {"preferences": ["m1"]},
        "forbid": ["forbidden"],
    },
    {
        "id": "lookup_without_keys_returns_nothing",
        "task": "lookup",
        "memories": [{"ref": "m1", "key": "interest", "value": "博物馆"}],
        "expect": {},
        "forbid": ["m1"],
    },
    {
        "id": "explicit_keys_replace_task_keys",
        "task": "transport",
        "keys": ["hotel_area"],
        "memories": [
            {"ref": "m1", "key": "hotel_area", "value": "西湖边"},
            {"ref": "forbidden", "key": "transport", "value": "少换乘"},
        ],
        "expect": {"preferences": ["m1"]},
        "forbid": ["forbidden"],
    },
    # ---------------- 硬限制通路 ----------------
    {
        "id": "constraint_returned_for_planner",
        "task": "planner",
        "memories": [{"ref": "m1", "key": "custom_rule", "value": "不坐夜班", "strength": "constraint"}],
        "expect": {"constraints": ["m1"]},
    },
    {
        "id": "constraint_not_forced_for_lookup",
        "task": "lookup",
        "memories": [{"ref": "m1", "key": "custom_rule", "value": "不坐夜班", "strength": "constraint"}],
        "expect": {},
        "forbid": ["m1"],
    },
    {
        "id": "constraint_survives_top_k_zero",
        "task": "planner",
        "top_k": 0,
        "memories": [
            {"ref": "m1", "key": "custom_rule", "value": "必须无障碍", "strength": "constraint"},
            {"ref": "m2", "key": "interest", "value": "博物馆"},
        ],
        "expect": {"constraints": ["m1"]},
        "forbid": ["m2"],
    },
    {
        "id": "legacy_cap_does_not_drop_constraints",
        "task": "planner",
        "max_constraints": 3,
        "memories": [
            {"ref": f"m{index}", "key": f"rule_{index}", "value": f"限制{index}", "strength": "constraint"}
            for index in range(5)
        ],
        # 即使旧客户端请求只给三条，五条限制也必须完整返回并参与校验。
        "expect": {"constraints": [f"m{index}" for index in range(5)], "omitted_constraints": 0},
    },
    # ---------------- 适用范围 ----------------
    {
        "id": "destination_scope_matches",
        "task": "planner",
        "context": {"destination_city": "杭州"},
        "memories": [{"ref": "m1", "key": "hotel_area", "value": "西湖边", "scope": "destination", "scope_value": "杭州"}],
        "expect": {"preferences": ["m1"]},
    },
    {
        "id": "destination_scope_other_city_excluded",
        "task": "planner",
        "context": {"destination_city": "成都"},
        "memories": [{"ref": "m1", "key": "hotel_area", "value": "西湖边", "scope": "destination", "scope_value": "杭州"}],
        "expect": {},
        "forbid": ["m1"],
    },
    {
        "id": "trip_scope_matches",
        "task": "planner",
        "trips": ["current"],
        "context": {"trip_id": "@current"},
        "memories": [{"ref": "m1", "key": "interest", "value": "博物馆", "scope": "trip", "scope_value": "@current"}],
        "expect": {"preferences": ["m1"]},
    },
    {
        "id": "trip_scope_needs_context_when_unknown",
        "task": "planner",
        # 旅行本身存在（保存时校验过），但本次查询没有给出旅行上下文。
        # 用硬限制：它可能改变可行方案，条件未知时必须先问。
        "trips": ["current"],
        "memories": [
            {"ref": "m1", "key": "custom_rule", "value": "必须住西湖边", "strength": "constraint",
             "scope": "trip", "scope_value": "@current"}
        ],
        "expect": {"needs_context": ["m1"], "questions": True},
    },
    {
        "id": "global_scope_always_applicable",
        "task": "planner",
        "memories": [{"ref": "m1", "key": "interest", "value": "博物馆"}],
        "expect": {"preferences": ["m1"]},
    },
    # ---------------- 条件未知 / 不匹配 ----------------
    {
        "id": "condition_unknown_constraint_asks",
        "task": "planner",
        "memories": [
            {"ref": "m1", "key": "mobility", "value": "避免楼梯", "strength": "constraint",
             "conditions": {"party": "with_parents"}}
        ],
        "expect": {"needs_context": ["m1"], "questions": True},
    },
    {
        "id": "condition_unknown_preference_is_silent",
        "task": "planner",
        # 普通偏好条件未知时只作候选，不打断用户追问（只有硬限制才必须澄清）。
        "memories": [{"ref": "m1", "key": "interest", "value": "博物馆", "conditions": {"party": "with_parents"}}],
        "expect": {"needs_context": ["m1"], "questions": False},
    },
    {
        "id": "condition_mismatch_excluded",
        "task": "planner",
        "context": {"party": "solo"},
        "memories": [{"ref": "m1", "key": "interest", "value": "博物馆", "conditions": {"party": "with_parents"}}],
        "expect": {},
        "forbid": ["m1"],
    },
    {
        "id": "condition_match_returns",
        "task": "planner",
        "context": {"party": "with_parents", "purpose": "leisure"},
        "memories": [
            {"ref": "m1", "key": "interest", "value": "博物馆", "conditions": {"party": "with_parents"}},
            {"ref": "m2", "key": "interest", "value": "自然景观", "conditions": {"purpose": "business"}},
        ],
        "expect": {"preferences": ["m1"]},
        "forbid": ["m2"],
    },
    {
        "id": "companion_subject_not_mixed_in",
        "task": "planner",
        "memories": [{"ref": "m1", "key": "interest", "value": "博物馆", "subject": "companion"}],
        "expect": {},
        "forbid": ["m1"],
    },
    # ---------------- 生命周期 ----------------
    {
        "id": "pending_candidate_not_used",
        "task": "planner",
        "proposals": [{"ref": "m1", "key": "interest", "value": "博物馆"}],
        "expect": {},
        "forbid": ["m1"],
    },
    {
        "id": "rejected_candidate_not_used",
        "task": "planner",
        "proposals": [{"ref": "m1", "key": "interest", "value": "博物馆", "reject": True}],
        "expect": {},
        "forbid": ["m1"],
    },
    {
        "id": "expired_record_not_used",
        "task": "planner",
        "created_at": datetime(2026, 10, 1, 12, 0),
        "now": datetime(2026, 12, 1, 12, 0),
        "memories": [
            {"ref": "m1", "key": "interest", "value": "博物馆", "expires_at": datetime(2026, 11, 1, 12, 0)},
            {"ref": "m2", "key": "interest", "value": "自然景观", "expires_at": datetime(2027, 1, 1, 12, 0)},
        ],
        "expect": {"preferences": ["m2"]},
        "forbid": ["m1"],
    },
    # ---------------- 本次覆盖与冲突 ----------------
    {
        "id": "explicit_override_moves_to_overridden",
        "task": "planner",
        "overrides": {"pace": "intensive"},
        "memories": [{"ref": "m1", "key": "pace", "value": "relaxed"}],
        "expect": {"overridden": ["m1"]},
        "forbid": ["m1"],
    },
    {
        "id": "explicit_choice_matching_preference_is_not_overridden",
        "task": "planner",
        "overrides": {"pace": "relaxed"},
        "memories": [{"ref": "m1", "key": "pace", "value": "relaxed"}],
        "expect": {"preferences": ["m1"]},
    },
    {
        "id": "constraint_conflicts_with_explicit_choice",
        "task": "planner",
        "overrides": {"pace": "intensive"},
        "memories": [{"ref": "m1", "key": "pace", "value": "relaxed", "strength": "constraint"}],
        "expect": {"constraints": ["m1"], "questions": True},
    },
    {
        "id": "two_constraints_same_key_require_clarification",
        "task": "planner",
        "context": {"destination_city": "杭州"},
        "memories": [
            {"ref": "m1", "key": "transport", "value": "只坐高铁", "strength": "constraint"},
            {"ref": "m2", "key": "transport", "value": "只坐飞机", "strength": "constraint",
             "scope": "destination", "scope_value": "杭州"},
        ],
        "expect": {"constraints": ["m1", "m2"], "questions": True},
    },
    {
        "id": "more_specific_pace_wins",
        "task": "planner",
        "context": {"destination_city": "杭州"},
        "memories": [
            {"ref": "global", "key": "pace", "value": "relaxed"},
            {"ref": "local", "key": "pace", "value": "intensive", "scope": "destination", "scope_value": "杭州"},
        ],
        "expect": {"preferences": ["local"], "overridden": ["global"]},
        "forbid": ["global"],
    },
    {
        "id": "ambiguous_pace_same_specificity_asks",
        "task": "planner",
        "context": {"party": "with_parents", "purpose": "leisure"},
        "memories": [
            {"ref": "m1", "key": "pace", "value": "relaxed", "conditions": {"party": "with_parents"}},
            {"ref": "m2", "key": "pace", "value": "intensive", "conditions": {"purpose": "leisure"}},
        ],
        "expect": {"overridden": ["m1", "m2"], "questions": True},
        "forbid": ["m1", "m2"],
    },
    {
        "id": "constraint_beats_soft_preference",
        "task": "planner",
        "context": {"destination_city": "杭州"},
        "memories": [
            {"ref": "hard", "key": "pace", "value": "relaxed", "strength": "constraint"},
            {"ref": "soft", "key": "pace", "value": "intensive", "scope": "destination", "scope_value": "杭州"},
        ],
        "expect": {"constraints": ["hard"], "overridden": ["soft"]},
        "forbid": ["soft"],
    },
    # ---------------- 同义词与关键词 ----------------
    {
        "id": "alias_relaxed_recall",
        "task": "planner",
        "text": "这次想轻松一点",
        "memories": [{"ref": "m1", "key": "pace", "value": "relaxed"}],
        "expect": {"preferences": ["m1"], "keyword_reason": True},
    },
    {
        "id": "alias_train_recall",
        "task": "transport",
        "text": "最好只坐高铁",
        "memories": [{"ref": "m1", "key": "transport", "value": "train"}],
        "expect": {"preferences": ["m1"]},
    },
    {
        "id": "custom_key_keyword_recall",
        "task": "lookup",
        "text": "博物馆",
        "memories": [
            {"ref": "m1", "key": "custom_activity", "value": "喜欢参观博物馆"},
            {"ref": "forbidden", "key": "custom_food", "value": "清淡饮食"},
        ],
        "expect": {"preferences": ["m1"], "keyword_reason": True},
        "forbid": ["forbidden"],
    },
    {
        "id": "unrelated_query_does_not_fill_top_k",
        "task": "planner",
        "text": "天文台",
        # custom_food 不是 planner 的任务属性，查询也没有相关词项：不应被召回。
        "memories": [{"ref": "forbidden", "key": "custom_food", "value": "清淡饮食"}],
        "expect": {},
        "forbid": ["forbidden"],
    },
    # ---------------- 裁剪 ----------------
    {
        "id": "top_k_limits_preferences",
        "task": "planner",
        "top_k": 1,
        "memories": [
            {"ref": "m1", "key": "interest", "value": "博物馆"},
            {"ref": "m2", "key": "diet", "value": "不吃辣"},
        ],
        # 两条同分同范围时谁留下由稳定次序键决定；这里只断言"只给 1 条、省 1 条"。
        "expect": {"preference_count": 1, "omitted_preferences": 1},
    },
    {
        "id": "multi_value_interest_coexists",
        "task": "planner",
        "memories": [
            {"ref": "m1", "key": "interest", "value": "博物馆"},
            {"ref": "m2", "key": "interest", "value": "自然景观"},
        ],
        "expect": {"preferences": ["m1", "m2"]},
    },
]
