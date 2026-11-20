"""对话主界面的业务路径：未接受草案可继续修改，仍经过原确认与正式写入流程。"""

from copy import deepcopy
from datetime import datetime

import pytest

from app.agents.coordinator import CoordinatorDecision
from app.domain.models import DayPlan
from app.domain.rules import canonicalize_day
from tests.helpers import FULL_REQ, confirm_requirements, create_trip


def test_conversation_edits_draft_without_accepting_it(service):
    """只改第二天生成替代草案，未修改日期不变，接受前不存在正式版本。"""
    trip_id = create_trip(service)["trip"]["id"]
    draft = confirm_requirements(service, trip_id)["draft"]
    changed = service.send_message(trip_id, "第二天改成室内活动，第一天和第三天别动，酒店不换")
    assert changed["pending_action"]["type"] == "plan_confirmation"
    assert changed["accepted_version"] is None
    assert changed["draft"]["id"] == draft["id"]
    changed = service.execute_conditions(trip_id)
    assert changed["draft"]["id"] != draft["id"]
    assert service.repo.get_version(draft["id"]).status.value == "rejected"
    for index in (0, 2):
        assert canonicalize_day(DayPlan.model_validate(draft["days"][index])) == canonicalize_day(DayPlan.model_validate(changed["draft"]["days"][index]))
    names = {"浙江省博物馆（孤山馆区）", "中国茶叶博物馆（龙井馆区）", "杭州博物馆", "胡雪岩故居"}
    sights = [item for item in changed["draft"]["days"][1]["items"] if item["type"] == "sight"]
    assert sights and all(item["title"] in names for item in sights)
    accepted = service.send_message(trip_id, "接受这份行程")
    assert accepted["accepted_version"]["id"] == changed["draft"]["id"]


def test_conversation_requirement_change_stages_until_execution(service):
    """修改预算/日期等条件需要重新确认需求，不能借修改草案自动批准新的条件。"""
    trip_id = create_trip(service)["trip"]["id"]
    draft = confirm_requirements(service, trip_id)["draft"]
    changed = service.send_message(trip_id, "预算改为7000元")
    assert changed["pending_action"]["type"] == "plan_confirmation"
    assert changed["draft"]["id"] == draft["id"]
    assert changed["requirements"]["budget"] == 7000
    assert changed["accepted_version"] is None
    assert service.repo.get_version(draft["id"]).status.value == "draft"
    planned = service.send_message(trip_id, "确认并开始规划")
    assert planned["pending_action"]["type"] == "plan_confirmation"
    assert planned["draft"]["budget"]["limit"] == 7000
    cancelled = service.send_message(trip_id, "取消")
    assert cancelled["accepted_version"] is None


def test_plain_conversation_can_collect_confirm_estimate_and_accept(service):
    """首页只发送用户原话，不依赖预填表单或默认明确偏好。"""
    created = service.create_trip(message="两人从哈尔滨去杭州玩三天，预算还没定，酒店还没订", requirements={})
    trip_id = created["trip"]["id"]
    assert created["pending_action"]["type"] == "clarification"
    assert created["requirements"]["preference_overrides"] == {}
    dates = service.send_message(trip_id, "2026-11-06至2026-11-08，最早6:30出发，最晚22:00到家")
    assert dates["pending_action"] is None
    assert dates["draft"] is None
    planned = service.send_message(trip_id, "确认需求")
    assert planned["pending_action"]["type"] == "plan_confirmation"
    assert planned["draft"]["budget"]["limit"] is None
    accepted = service.send_message(trip_id, "接受行程")
    assert accepted["accepted_version"] is not None
    history = service.workflow.history.list(trip_id, limit=200)["items"]
    assert any(row["kind"] == "user_request" and "两人从" in row["content"].get("message", "") for row in history)


@pytest.mark.parametrize("questions", [[], ["", "   ", "\n"]])
def test_completed_conditions_leave_empty_clarification(service, monkeypatch, questions):
    """补齐返程时间后，即使模型仍返回 clarify，也不能生成空补问卡。"""
    partial = deepcopy(FULL_REQ)
    partial.pop("latest_return")
    created = create_trip(service, partial)
    assert created["pending_action"]["type"] == "clarification"

    def decide(self, *, req, **kwargs):
        updated = req.model_copy(update={"latest_return": datetime.fromisoformat(FULL_REQ["latest_return"])})
        return CoordinatorDecision(intent="clarify", requirements=updated, questions=questions,
                                   patch_fields=["latest_return"], mode="llm")

    monkeypatch.setattr("app.agents.coordinator.CoordinatorAgent.decide", decide)
    view = service.send_message(created["trip"]["id"], "晚上十点前")
    assert view["pending_action"] is None
    assert view["requirements"]["latest_return"].endswith("22:00:00")
    assert view["accepted_version"] is None


def test_real_missing_condition_and_specific_question_still_clarify(service, monkeypatch):
    """必填缺项与模型提出的具体问题都保留，不因修空卡丢弃真实歧义。"""
    partial = deepcopy(FULL_REQ)
    partial.pop("latest_return")
    created = create_trip(service, partial)

    def decide(self, *, req, **kwargs):
        return CoordinatorDecision(intent="clarify", requirements=req,
                                   questions=["  返程时间按到家还是到站计算？  ", ""], mode="llm")

    monkeypatch.setattr("app.agents.coordinator.CoordinatorAgent.decide", decide)
    view = service.send_message(created["trip"]["id"], "返程时间还不确定")
    assert view["pending_action"]["type"] == "clarification"
    questions = view["pending_action"]["data"]["questions"]
    assert any("最晚几点" in q for q in questions)
    assert "返程时间按到家还是到站计算？" in questions
    assert all(q.strip() for q in questions)


def test_specific_ambiguity_can_clarify_even_when_required_fields_complete(service, monkeypatch):
    def decide(self, *, req, **kwargs):
        return CoordinatorDecision(intent="clarify", requirements=req,
                                   questions=["要保留原来的出发日期，还是改用新日期？"], mode="llm")

    monkeypatch.setattr("app.agents.coordinator.CoordinatorAgent.decide", decide)
    view = create_trip(service)
    assert view["pending_action"]["type"] == "clarification"
    assert view["pending_action"]["data"]["questions"] == ["要保留原来的出发日期，还是改用新日期？"]
