from __future__ import annotations

import pytest

from app.domain.models import ProposalStatus, VersionStatus
from app.domain.rules import canonicalize_day
from tests.helpers import EARLIEST, FULL_REQ, confirm_requirements, create_trip, d, planned_trip


def test_happy_path_and_local_revision(service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    version1 = accepted["accepted_version"]
    assert version1["version_number"] == 1
    assert len(version1["days"]) == 3
    assert version1["budget"]["total"] > 0
    # 第一天到达后才有游玩时间；最后一天要留出返程。
    # 到达酒店时间 = 班次到达 + 出站/取行李 + 站到酒店接驳 + 入住，
    # 因此比“到达时刻 + 接驳”晚；这是统一门到门计算的结果，不是额外手工缓冲。
    assert version1["days"][0]["window_start"].endswith("14:25:00")
    assert version1["days"][2]["window_end"].endswith("11:50:00")
    # 最早发车／起飞 06:30：07:30 出发的空铁组合可用，家庭接驳可以早于边界。
    outbound = service.workflow.get_state(trip_id)["outbound"]
    assert outbound["segments"][0]["code"] == "MU5142"
    assert outbound["door_to_door"] and outbound["leave_home"] < EARLIEST
    assert outbound["segments"][0]["depart"] >= EARLIEST
    assert any(item["type"] == "transport" for item in version1["days"][0]["items"])
    assert any(item["type"] == "sight" for item in version1["days"][1]["items"])

    revised = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    revised = service.execute_conditions(trip_id)
    assert revised["pending_action"]["type"] == "proposal_confirmation"
    proposal = revised["proposal"]
    assert proposal["scope_day_indexes"] == [1]
    assert proposal["base_version_number"] == 1
    diff = proposal["diff"]
    assert [day["day_index"] for day in diff["days"]] == [1]
    assert diff["added_count"] >= 1
    assert diff["removed_count"] >= 1
    # 只改第二天：第一、三天必须与基准完全一致
    assert canonicalize_day_dict(version1["days"][0]) == canonicalize_day_dict(revised["accepted_version"]["days"][0])
    assert canonicalize_day_dict(version1["days"][2]) == canonicalize_day_dict(revised["accepted_version"]["days"][2])

    accepted2 = service.respond(trip_id, "accept", {})
    assert accepted2["trip"]["stage"] == "accepted"
    assert accepted2["accepted_version"]["version_number"] == 2
    day2_items = [item for item in accepted2["accepted_version"]["days"][1]["items"] if item["type"] == "sight"]
    assert day2_items
    indoor_names = {"浙江省博物馆（孤山馆区）", "中国茶叶博物馆（龙井馆区）", "杭州博物馆", "胡雪岩故居"}
    assert all(item["title"] in indoor_names for item in day2_items)
    # 未修改日期仍一致
    assert canonicalize_day_dict(accepted2["accepted_version"]["days"][0]) == canonicalize_day_dict(version1["days"][0])
    assert canonicalize_day_dict(accepted2["accepted_version"]["days"][2]) == canonicalize_day_dict(version1["days"][2])


def canonicalize_day_dict(day):
    from app.domain.models import DayPlan
    return canonicalize_day(DayPlan.model_validate(day))


def test_revision_cancel_keeps_current_version(service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    version1 = accepted["accepted_version"]
    revised = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    revised = service.execute_conditions(trip_id)
    assert revised["pending_action"]["type"] == "proposal_confirmation"
    cancelled = service.respond(trip_id, "cancel", {})
    assert cancelled["trip"]["stage"] == "accepted"
    assert cancelled["accepted_version"]["id"] == version1["id"]
    assert cancelled["pending_action"] is None
    proposals = service.repo.list_proposals(trip_id)
    assert proposals[-1].status == ProposalStatus.CANCELLED


def test_plan_cancel_does_not_create_accepted_version(service):
    created = create_trip(service)
    trip_id = created["trip"]["id"]
    confirmed = confirm_requirements(service, trip_id)
    assert confirmed["pending_action"]["type"] == "plan_confirmation"
    cancelled = service.respond(trip_id, "cancel", {})
    assert cancelled["accepted_version"] is None
    assert cancelled["trip"]["stage"] == "planning"
    versions = service.repo.list_versions(trip_id)
    assert versions and versions[0].status == VersionStatus.REJECTED


def test_replanning_clears_previous_budget_react_decision_in_checkpoint(service):
    created = create_trip(service)
    trip_id = created['trip']['id']
    confirm_requirements(service, trip_id)
    service.respond(trip_id, 'cancel', {})
    service.workflow.graph.update_state(service.workflow._config(trip_id), {
        'budget_react': {'status': 'needs_user_input', 'summary': '旧一轮预算结论'},
        'transport_refresh_required': True,
    })
    result = service.execute_conditions(trip_id)
    assert result['draft'], result.get('pending_action')
    state = service.workflow.get_state(trip_id)
    assert state['budget_react'] == {}
    assert not state['transport_refresh_required']
    assert '旧一轮' not in str(result['pending_action'])


def test_missing_information_only_asks_unknowns(service):
    created = service.create_trip(
        message="两人从哈尔滨去杭州玩三天，喜欢自然景观，节奏轻松，酒店已经订好。",
        requirements={},
    )
    assert created["pending_action"]["type"] == "clarification"
    questions = "".join(created["pending_action"]["data"]["questions"])
    assert "出发日期" in questions
    assert "预算多少" not in questions  # 未给预算可先估算，不能卡住新旅行。
    assert "酒店" in questions
    assert "这次从哪里出发" not in questions
    assert "玩几天" not in questions
    req = created["requirements"]
    assert req["origin_city"] == "哈尔滨"
    assert req["destination_city"] == "杭州"
    assert req["duration_days"] == 3
    assert req["travelers"]["adults"] == 2
    assert req["hotel"]["booked"] is True


def test_tool_failure_is_explicit_no_fake_itinerary(service):
    requirements = dict(FULL_REQ)
    requirements["destination_city"] = "成都"
    created = create_trip(service, requirements)
    trip_id = created["trip"]["id"]
    confirmed = confirm_requirements(service, trip_id)
    assert confirmed["trip"]["stage"] == "failed"
    assert confirmed["pending_action"]["type"] == "error"
    assert confirmed["accepted_version"] is None
    joined = " ".join(ev["summary"] for ev in confirmed["evidence"])
    assert "离线演示只包含杭州" in joined
    assert any(ev["status"] == "failed" for ev in confirmed["evidence"])
    assert all("成都" not in day["title"] for day in (confirmed.get("draft") or {}).get("days", []))


def test_budget_exceeded_stops_after_ineffective_repair(service):
    """同一组预算问题在返工后没有变化时不再重复生成整份行程。"""
    requirements = dict(FULL_REQ)
    requirements["budget"] = 1000
    created = create_trip(service, requirements)
    trip_id = created["trip"]["id"]
    result = confirm_requirements(service, trip_id)
    assert result["trip"]["stage"] == "failed"
    assert result["pending_action"]["type"] == "unresolved_issues"
    issues = result["pending_action"]["data"]["issues"]
    assert any(issue["code"] == "budget_exceeded" for issue in issues)
    # 结构化问题说明责任模块与是否已证实，而不是只给一句话。
    exceeded = next(issue for issue in issues if issue["code"] == "budget_exceeded")
    assert exceeded["category"] == "budget" and exceeded["owner"] in {"transport", "planner"}
    assert result["accepted_version"] is None
    events = service.events(trip_id)
    # 只尝试一次：第二轮发现问题集合与上一轮完全相同，明确停止而不是继续重跑。
    assert sum(1 for ev in events if ev["event_type"] == "repair_request") == 1
    assert any("没有发生变化" in str(ev["summary"]) for ev in events)
    # 工作流正常结束不等于业务成功：运行状态区分开。
    assert service.repo.get_run(result["run"]["id"])["status"] == "completed_with_issues"


def test_budget_incomplete_warns_but_plan_can_be_accepted(service):
    requirements = dict(FULL_REQ)
    requirements["hotel"] = dict(FULL_REQ["hotel"])
    requirements["hotel"].pop("total_price")
    accepted = planned_trip(service, requirements)
    version = accepted["accepted_version"]
    assert version["budget"]["complete"] is False
    assert any("住宿" in reason for reason in version["budget"]["incomplete_reasons"])
    assert any(issue["code"] == "budget_incomplete" for issue in version["issues"])


def test_purchased_ticket_is_locked_and_counted_once(service):
    requirements = dict(FULL_REQ)
    requirements["budget"] = 8000
    requirements["purchased"] = [
        {
            "direction": "outbound",
            "mode": "flight",
            "code": "MU2718",
            "from_station": "哈尔滨太平国际机场",
            "to_station": "杭州萧山国际机场",
            "depart": d(0) + "T09:20",
            "arrive": d(0) + "T12:55",
            "price_total": 2000,
        }
    ]
    accepted = planned_trip(service, requirements)
    view = accepted
    outbound_plan = view["transport"]["outbound"]
    assert outbound_plan["provider_mode"] == "purchased"
    version = view["accepted_version"]
    assert version["budget"]["transport_outbound"] == 2000
    transport_items = [item for item in version["days"][0]["items"] if item["type"] == "transport"]
    assert transport_items and transport_items[0]["locked"] is True
    assert "MU2718" in transport_items[0]["title"]


def test_stale_proposal_cannot_override_new_version(service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    version1 = accepted["accepted_version"]
    revised = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换。")
    revised = service.execute_conditions(trip_id)
    assert revised["pending_action"]["type"] == "proposal_confirmation"

    # 模拟另一个请求先确认了更新的版本
    fake = service.repo.get_version(version1["id"]).model_copy(deep=True)
    fake.id = "ver_newer"
    fake.version_number = 99
    fake.summary = "并发的更新版本"
    service.repo.save_version(fake)
    service.repo.accept_version(trip_id, fake)

    result = service.respond(trip_id, "accept", {})
    assert result["pending_action"]["type"] == "version_conflict"
    assert result["accepted_version"]["id"] == "ver_newer"
    proposal = service.repo.list_proposals(trip_id)[-1]
    assert proposal.status == ProposalStatus.CONFLICT


def test_requirements_can_be_staged_after_acceptance(service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    updated = service.update_requirements(trip_id, {"budget": 9000})
    assert updated["accepted_version"] == accepted["accepted_version"]
    assert updated["condition_updates"]["count"] > 0

def test_out_of_range_revision_day_asks_for_valid_scope(service):
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    result = service.send_message(trip_id, "第五天改成室内活动。")
    result = service.execute_conditions(trip_id)
    assert result["pending_action"]["type"] == "clarification"
    assert "共 3 天" in " ".join(result["pending_action"]["data"]["questions"])
    assert result["accepted_version"]["version_number"] == 1
