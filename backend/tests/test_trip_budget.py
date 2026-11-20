"""预算双路径的业务验收：需求、生成、接受、修改以及用户上限和系统估算的区分。"""

from copy import deepcopy
from datetime import date

import pytest

from app.agents.coordinator import _extract_patch, apply_requirements_patch, CoordinatorAgent, LLMDecision
from app.agents.planner import PlannerAgent
from app.config import Settings
from app.domain.costing import planning_cost_guidance, spending_standard
from app.domain.models import BudgetMode, PoiInfo, TransportOption, TripRequirements, TripStage
from app.domain.rules import build_budget
from tests.helpers import FULL_REQ


def estimate_request(**changes):
    """沿用完整演示路线，只改变预算与住宿条件，不依赖外部价格服务。"""
    data = deepcopy(FULL_REQ)
    data.pop("budget")
    data["hotel"] = {"booked": False}
    data.update(changes)
    return data


def test_estimated_trip_can_generate_accept_and_revise(service):
    """未知预算完整走主链；估算住宿、费用区间和接受后的无限额状态均持久化。"""
    created = service.create_trip(message="预算还没想好，先帮我估算", requirements=estimate_request())
    trip_id = created["trip"]["id"]
    assert created["pending_action"]["type"] == "requirements_confirmation"
    assert created["requirements"]["budget_mode"] == "estimate"
    planned = service.respond(trip_id, "confirm", {})
    assert planned["pending_action"]["type"] == "plan_confirmation"
    budget = planned["draft"]["budget"]
    assert budget["mode"] == "estimate" and budget["limit"] is None
    assert budget["accommodation"] == 800
    assert budget["estimate_low"] < budget["total"] < budget["estimate_high"]
    assert "住宿" in budget["estimated_categories"] and budget["assumptions"]
    accepted = service.respond(trip_id, "accept", {})
    assert accepted["requirements"]["budget"] is None
    assert accepted["accepted_version"]["budget"]["limit"] is None
    revised = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换")
    revised = service.execute_conditions(trip_id)
    assert revised["pending_action"]["type"] == "proposal_confirmation"
    assert revised["proposal"]["budget"]["accommodation"] == 800
    assert revised["proposal"]["budget"]["limit"] is None


def test_user_can_switch_budget_mode_by_message_before_planning(service):
    """用户估算请求清除旧上限，后续给金额可重新进入按预算规划。"""
    created = service.create_trip(message="", requirements=deepcopy(FULL_REQ))
    trip_id = created["trip"]["id"]
    estimated = service.send_message(trip_id, "预算还没定，先帮我估算")
    assert estimated["requirements"]["budget_mode"] == "estimate"
    assert estimated["requirements"]["budget"] is None
    known = service.send_message(trip_id, "全员预算5000元")
    assert known["requirements"]["budget_mode"] == "known"
    assert known["requirements"]["budget"] == 5000


def test_legacy_json_and_explicit_amount_patch_select_known_budget():
    """旧 JSON 自带金额时保持上限；只更新金额也能从估算模式切回，避免被旧模式吞掉。"""
    legacy = TripRequirements.model_validate(FULL_REQ)
    assert legacy.budget_mode == BudgetMode.KNOWN and legacy.budget_limit_group() == 6500
    estimated = apply_requirements_patch(legacy, {"budget_mode": "estimate"})
    assert estimated.budget is None and estimated.budget_limit_group() is None
    updated = apply_requirements_patch(estimated, {"budget": 3000, "budget_scope": "per_person"})
    assert updated.budget_limit_group() == 6000
    assert not any(field.field == "budget" for field in estimated.required_missing())
    assert any(field.field == "budget" for field in TripRequirements(budget_mode="known").required_missing())


def test_project_price_does_not_become_trip_budget():
    """未知预算与每晚房价同句出现时，项目金额不能生成总预算上限。"""
    patch = _extract_patch("预算不知道，酒店每晚300元，帮我估算费用", TripRequirements())
    assert patch["budget_mode"] == "estimate" and "budget" not in patch


@pytest.mark.parametrize("style,hotel,meal", [("economy", 1000, 45), ("standard", 1600, 75), ("comfort", 2800, 120)])
def test_accommodation_counts_rooms_and_nights_once(style, hotel, meal):
    """房间×晚数按全组计费，不再乘人数；消费档次同时作用于餐饮标准。"""
    req = TripRequirements.model_validate(estimate_request(spending_style=style, accommodation_rooms=2))
    req._offline_demo = True
    budget = build_budget(req, [], None, None)
    assert budget.accommodation == hotel
    assert spending_standard(req)["meal"] == meal
    assert not budget.complete  # 往返报价仍缺失，不能把区间误称整趟已核验价格。
    assert all("住宿" not in reason for reason in budget.incomplete_reasons)


def test_booked_unknown_and_daytrip_do_not_invent_accommodation():
    """已订未知账单保持缺项；真正单日旅行没有住宿支出。"""
    booked = TripRequirements.model_validate(estimate_request(hotel={"booked": True}))
    budget = build_budget(booked, [], None, None)
    assert budget.accommodation == 0 and any("已订酒店价格未知" in reason for reason in budget.incomplete_reasons)
    daytrip = TripRequirements(start_date=date(2026, 11, 6), end_date=date(2026, 11, 6))
    daily = build_budget(daytrip, [], None, None)
    assert daily.accommodation == 0 and "住宿" not in daily.estimated_categories


def test_known_budget_changes_activity_recommendation():
    """有金额上限时，活动预留能使同类低价候选优先；估算模式保持兴趣评分顺序。"""
    req = TripRequirements(start_date=date(2026, 11, 6), end_date=date(2026, 11, 6), budget=300,
                           spending_style="economy", travelers={"adults": 2}, interests=["自然"])
    pois = [PoiInfo(name="收费景点", category="自然", ticket_price=100, rating=5),
            PoiInfo(name="免费公园", category="自然", ticket_price=0, rating=4)]
    planner = PlannerAgent(Settings(_env_file=None, offline_demo=True), None)
    guide = planning_cost_guidance(req, TransportOption(), TransportOption())
    assert planner._rank_pois(req, pois, guidance=guide)[0].name == "免费公园"
    estimated = apply_requirements_patch(req, {"budget_mode": "estimate"})
    assert planner._rank_pois(estimated, pois, guidance=planning_cost_guidance(estimated, None, None))[0].name == "收费景点"


def test_model_amount_patch_carries_mode_to_requirement_confirmation():
    """真实协调入口的结构化补丁带出预算模式，确认编辑不会保留旧估算状态。"""
    class Model:
        """只返回模型结构，不查询外部服务。"""
        available = True

        def invoke_json(self, **kwargs):
            """模拟用户明确提供金额后的合法模型响应。"""
            return LLMDecision(requirements_patch={"budget": 3000})

    decision = CoordinatorAgent(Settings(_env_file=None, offline_demo=False), Model()).decide(
        req=TripRequirements(), message="预算3000元", stage=TripStage.COLLECTING,
        accepted_summary="", runtime=None)
    assert decision.requirements.budget_mode == BudgetMode.KNOWN
    assert "budget_mode" in decision.patch_fields
