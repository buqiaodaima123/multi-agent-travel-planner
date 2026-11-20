"""核验问题的分类与返工路由。

问题不只是“错了”，还要说明：属于哪一类、由哪个模块负责、是已证实还是缺证据、
是否需要用户决定。路由只消费这些结构化字段，不解析消息文本。
"""

from __future__ import annotations

from typing import Any

from app.domain.models import Severity, ValidationIssue

# code → (category, owner, evidence_state, requires_user_decision)
ROUTING: dict[str, tuple[str, str, str, bool]] = {
    # 需求与硬条件冲突：只能由用户决定，系统不能自行放宽。
    "requirements_missing": ("constraint", "user", "proven", True),
    "date_inconsistent": ("constraint", "user", "proven", True),
    "date_duration_mismatch": ("constraint", "user", "proven", True),
    "earliest_departure_date_mismatch": ("constraint", "user", "proven", True),
    "latest_return_date_mismatch": ("constraint", "user", "proven", True),
    "time_window_invalid": ("constraint", "user", "proven", True),
    "date_range_too_long": ("constraint", "planner", "proven", False),
    # 交通时间/报价/接驳由交通模块补查或重新组合。
    "transport_price_incomplete": ("price", "transport", "missing", False),
    "transport_price_unknown": ("price", "transport", "missing", False),
    "transport_availability_unknown": ("price", "transport", "missing", False),
    "home_arrival_estimated": ("time", "transport", "missing", False),
    "transport_transfer_estimated": ("time", "transport", "missing", False),
    "intercity_transfer_unverified": ("time", "transport", "missing", False),
    "transport_time_conflict": ("time", "transport", "proven", False),
    # 景点/餐厅/酒店资料缺失由资料模块补查。
    "sight_without_evidence": ("evidence", "research", "missing", False),
    "poi_not_open": ("content", "research", "proven", False),
    "poi_closed": ("content", "research", "proven", False),
    "poi_closed_weekday": ("content", "research", "proven", False),
    "reservation_unverified": ("evidence", "research", "missing", False),
    "public_place_hours_unknown": ("evidence", "research", "missing", False),
    "public_place_price_unverified": ("price", "research", "missing", False),
    "public_place_price_unknown": ("price", "research", "missing", False),
    "public_place_reference_changed": ("evidence", "research", "missing", False),
    "public_place_closed": ("content", "research", "proven", False),
    "public_place_outside_hours": ("sequence", "planner", "proven", False),
    "public_place_cost_mismatch": ("price", "planner", "proven", False),
    "public_place_reservation_deadline": ("content", "user", "proven", True),
    "public_place_reservation_pending": ("evidence", "research", "missing", False),
    # 日程顺序、时间冲突与内容质量由规划模块返工。
    "item_overlap": ("sequence", "planner", "proven", False),
    "item_date_mismatch": ("sequence", "planner", "proven", False),
    "outside_playable_window": ("sequence", "planner", "proven", False),
    "day_count_mismatch": ("sequence", "planner", "proven", False),
    "day_index_invalid": ("sequence", "planner", "proven", False),
    "meal_outside_hours": ("sequence", "planner", "proven", False),
    "scope_violation": ("sequence", "planner", "proven", False),
    "scope_day_missing": ("sequence", "planner", "proven", False),
    "locked_hotel_changed": ("constraint", "user", "proven", True),
    "locked_transport_changed": ("constraint", "user", "proven", True),
    "required_landmark_missing": ("content", "planner", "proven", False),
    "sight_duplicate": ("content", "planner", "proven", False),
    "meal_duplicate": ("content", "planner", "proven", False),
    "pace_capacity_exceeded": ("content", "planner", "proven", False),
    "transfer_duration_short": ("time", "planner", "proven", False),
    "transfer_duration_excessive": ("time", "planner", "proven", False),
    "transfer_duration_long": ("time", "planner", "proven", False),
    "weather_outdoor_conflict": ("content", "planner", "proven", False),
    "budget_exceeded": ("budget", "planner", "proven", False),
    "budget_incomplete": ("price", "transport", "missing", False),
    "evidence_reference_missing": ("evidence", "planner", "missing", False),
    "validator_llm_failed": ("evidence", "validator", "unknown", False),
}

# 明确不属于“返工能解决”的问题：只提示或要求用户决定。
USER_OWNED = {"user"}
OWNER_ORDER = ("transport", "research", "planner")


def apply_routing(issue: ValidationIssue) -> ValidationIssue:
    """按 code 补齐分类；已经显式设置过分类的问题保持不变。

    `content / planner / proven / 不需要用户决定` 是模型的默认值，因此当问题仍是
    这组默认值时按 code 补齐；调用方明确写出的路由（例如预算超限归交通）不会被覆盖。
    """
    spec = ROUTING.get(issue.code)
    is_default = (issue.category == "content" and issue.owner == "planner"
                  and issue.evidence_state == "proven" and not issue.requires_user_decision)
    if spec and is_default:
        issue.category, issue.owner, issue.evidence_state, issue.requires_user_decision = spec  # type: ignore[assignment]
    return issue


def route_issues(issues: list[ValidationIssue]) -> list[ValidationIssue]:
    for issue in issues:
        apply_routing(issue)
    return issues


def fingerprint(issue: ValidationIssue) -> str:
    """同一问题时指纹不变；用它判断返工是否真的改变了什么。"""
    return "|".join(str(part) for part in (
        issue.code, issue.day_index, issue.item_id, issue.severity.value, issue.message))


def fingerprint_set(issues: list[ValidationIssue]) -> set[str]:
    return {fingerprint(issue) for issue in issues if issue.severity == Severity.ERROR}


def repair_target(issues: list[ValidationIssue]) -> str:
    """返工入口：user / transport / research / planner / none。

    只有可自动修复的错误才进入返工；纯缺证据且无法补查时明确停止，不空转。
    """
    errors = [issue for issue in issues if issue.severity == Severity.ERROR]
    if any(issue.requires_user_decision or issue.owner in USER_OWNED for issue in errors):
        return "user"
    fixable = [issue for issue in errors if issue.fixable]
    if not fixable:
        if any(issue.source == "agent" and issue.evidence_state == "proven"
               and issue.category != "evidence" for issue in errors):
            return "user"
        return "none"
    for owner in OWNER_ORDER:
        if any(issue.owner == owner for issue in fixable):
            return owner
    return "planner"


def describe_route(issues: list[ValidationIssue]) -> dict[str, Any]:
    """给执行记录/前端用的路由摘要，不包含问题正文以外的推断。"""
    errors = [issue for issue in issues if issue.severity == Severity.ERROR]
    return {
        "target": repair_target(issues),
        "error_count": len(errors),
        "fixable": sum(1 for issue in errors if issue.fixable),
        "requires_user_decision": any(issue.requires_user_decision for issue in errors),
        "by_owner": {owner: sum(1 for issue in errors if issue.owner == owner)
                     for owner in (*OWNER_ORDER, "user", "validator")},
        "by_category": {category: sum(1 for issue in errors if issue.category == category)
                        for category in ("time", "price", "budget", "evidence", "content", "sequence", "constraint")},
        "missing_evidence": sum(1 for issue in errors if issue.evidence_state != "proven"),
    }
