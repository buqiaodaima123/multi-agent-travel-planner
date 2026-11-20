"""提示词修正回归：验证真实输入输出边界，不把模型替身当成语义效果验收。"""

from __future__ import annotations

from datetime import date, datetime
import json

import pytest
from pydantic import ValidationError

from app.agents.coordinator import CoordinatorAgent, LLMDecision, apply_requirements_patch
from app.agents.planner import PlanItemOut, PlanOut, PlannerAgent
from app.agents.research import ResearchResult
from app.agents.validator import IssuesOut, ValidatorAgent, validation_evidence
from app.config import Settings
from app.domain.models import BudgetBreakdown, DayPlan, Evidence, GeoPoint, ItineraryItem, PoiInfo, TransportOption, TripRequirements, TripStage
from app.domain.policies import PACE_SIGHTS, effective_sights_limit
from app.domain.requirements_patch import RequirementsPatch
from app.domain.rules import build_budget, validate_itinerary
from app.errors import ModelOutputError
from app.memory.contracts import MemoryResult
from app.memory.effects import interpret_effects
from tests.test_agent_framework import make_client
from tests.test_memory_effects import _hit


class CaptureLLM:
    """捕获调用数据并返回明确输出，测试应用接线，不执行外部请求。"""

    available = True

    def __init__(self, output):
        self.output, self.calls = output, []

    def invoke_json(self, **task):
        self.calls.append(task)
        return self.output


@pytest.mark.parametrize('locked,scope,code,expected', [
    (False, [], 'route_unrealistic', True),
    (False, [], 'pace_conflict', True),
    (False, [], 'evidence_insufficient', False),
    (True, [], 'route_unrealistic', False),
    (False, [1], 'route_unrealistic', False),
])
def test_semantic_schedule_errors_repair_only_editable_items(locked,scope,code,expected):
    entry=ItineraryItem(type='rest',title='酒店休息',start=datetime(2026,11,6,13),
                        end=datetime(2026,11,6,14),locked=locked)
    day=DayPlan(date=date(2026,11,6),day_index=0,items=[entry],
                window_start=datetime(2026,11,6,9),window_end=datetime(2026,11,6,18))
    llm=CaptureLLM(IssuesOut.model_validate({'issues':[{'code':code,'severity':'error',
        'message':'合成接驳缺口','day_index':0,'item_id':entry.id}]}))
    issues=ValidatorAgent(Settings(_env_file=None,offline_demo=False),llm).validate(
        req=request(),days=[day],budget=BudgetBreakdown(),evidence=[],windows={0:(day.window_start,day.window_end)},
        base_days=None,scope_day_indexes=scope,runtime=None)
    assert next(i for i in issues if i.source=='agent' and i.code==code).fixable is expected


def request():
    """构造单日双人任务，避免复杂票务数据掩盖本轮费用与契约反例。"""
    return TripRequirements(origin_city="北京", destination_city="成都", start_date=date(2026, 11, 6),
                            end_date=date(2026, 11, 6), travelers={"adults": 2}, pace="balanced")


def item(kind="sight", **changes):
    """活动输出只有明确的候选证据；模型金额故意给错，检验代码是否真正修正。"""
    return {"type": kind, "title": "候选景点", "start": "2026-11-06T09:00:00", "end": "2026-11-06T10:00:00",
            "cost": 100, "evidence_ids": ["ev_poi"], **changes}


def plan(llm, *, research=None, req=None, **options):
    """调用生产规划入口，经过 Schema 输出后的金额规范化与系统条目处理。"""
    req = req or request()
    return PlannerAgent(Settings(_env_file=None, offline_demo=False), llm).plan(
        req=req, research=research or ResearchResult(pois=[PoiInfo(name="候选景点", ticket_price=100, evidence_id="ev_poi")]),
        outbound=TransportOption(), inbound=TransportOption(),
        windows={0: (datetime(2026, 11, 6, 8), datetime(2026, 11, 6, 20))},
        base_days=options.pop("base_days", None), scope_day_indexes=options.pop("scope_day_indexes", []),
        instruction="", runtime=None, **options,
    )


@pytest.mark.parametrize("patch", [
    {"destination": "成都"}, {"travelers": {"adult": 2}}, {"hotel": {"price": 300}},
    {"hotel": {"location": {"latitude": 30}}}, {"destination_city": None},
    {"destination_city": " "}, {"hotel": None}, {"travelers": {"adults": None}},
    {"travel_context": {"party": "parents"}}, {"budget_scope": "person"},
    {"allowed_modes": ["plane"]}, {"budget": -1}, {"max_transfers": -1},
])
def test_invalid_patch_is_rejected_before_merge(patch):
    """字段误拼、嵌套误拼和 null 不再先通过 Schema 再静默丢失。"""
    with pytest.raises(ValidationError):
        LLMDecision.model_validate({"requirements_patch": patch})


def test_partial_patch_preserves_other_nested_values_and_explicit_zero():
    """新增儿童、取消婴儿、修改地址或取消预付都不会注入嵌套默认值。"""
    original = TripRequirements(travelers={"adults": 2, "children": 0, "infants": 1},
                                hotel={"booked": True, "name": "原酒店", "prepaid": True, "total_price": 600},
                                travel_context={"party": "family", "purpose": "leisure"})
    raw = {"travelers": {"children": 1, "infants": 0}, "hotel": {"address": "新地址", "prepaid": False},
           "travel_context": {"purpose": "business"}, "interests": [], "max_transfers": 0}
    patch = RequirementsPatch.model_validate(raw).to_patch()
    assert patch == raw
    updated = apply_requirements_patch(original, patch)
    assert updated.travelers.adults == 2 and updated.travelers.children == 1 and updated.travelers.infants == 0

    assert updated.hotel.booked and updated.hotel.name == "原酒店" and updated.hotel.total_price == 600
    assert not updated.hotel.prepaid and updated.travel_context.party == "family"
    assert RequirementsPatch().to_patch() == {}


def test_explicitly_cancelling_transfer_limit_does_not_clear_other_conditions():
    req=TripRequirements(origin_city='保留城市',max_transfers=0)
    patch=RequirementsPatch.model_validate({'max_transfers':None}).to_patch()
    changed=apply_requirements_patch(req,patch)
    assert changed.max_transfers is None and changed.origin_city==req.origin_city


def test_patch_schema_is_explicit_without_null_omission_default():
    """模型实际看到字段、枚举及嵌套结构，不再是任意对象或具有 null 默认值的假契约。"""
    schema = LLMDecision.model_json_schema()
    patch = schema["$defs"]["RequirementsPatch"]
    assert patch["additionalProperties"] is False
    assert {"destination_city", "hotel", "travelers", "budget_scope"} <= set(patch["properties"])
    assert "required" not in patch
    assert schema["$defs"]["HotelPatch"]["additionalProperties"] is False
    assert "default" not in patch["properties"]["destination_city"]


def test_patch_error_uses_real_json_repair_and_keeps_current_request(repo):
    """通过实际 LLMClient 修复字段误写，再进入协调入口，确认不是仅做静态 Schema 检查。"""
    replies = [json.dumps({"requirements_patch": {"destination": "成都"}}),
               json.dumps({"requirements_patch": {"destination_city": "成都"}})]
    llm, model = make_client(repo, replies)
    result = CoordinatorAgent(llm.settings, llm).decide(req=TripRequirements(origin_city="北京"), message="去成都",
                                                       stage=TripStage.COLLECTING, accepted_summary="", runtime=None)
    assert result.requirements.destination_city == "成都" and result.requirements.origin_city == "北京"
    assert len(model.messages) == 2
    assert json.loads(model.messages[1][1].content)["user_message"] == "去成都"


def test_time_only_patch_is_attached_to_known_date():
    """Schema 解析后的 time 输出带秒，合并层仍需正确挂到旅行日期。"""
    patch = RequirementsPatch(earliest_departure="08:30", latest_return="21:45").to_patch()
    result = apply_requirements_patch(request(), patch)
    assert result.earliest_departure == datetime(2026, 11, 6, 8, 30)
    assert result.latest_return == datetime(2026, 11, 6, 21, 45)


@pytest.mark.parametrize("output", [{"days": [], "error": None}, {"days": [], "error": " "},
                                    {"days": [{"day_index": 0, "date": "2026-11-06"}], "error": "缺少证据"}])
def test_plan_success_and_failure_cannot_be_mixed(output):
    """失败不能附带可用行程，空成功也不能绕过明确拒绝规则。"""
    with pytest.raises(ValidationError):
        PlanOut.model_validate(output)


@pytest.mark.parametrize("revision", [False, True])
def test_insufficient_evidence_refusal_works_for_both_modes(revision):
    """初次规划和局部修改都应接受明确的业务拒绝，不强迫模型补造行程。"""
    llm = CaptureLLM(PlanOut(error="缺少可用候选景点证据"))
    with pytest.raises(ModelOutputError, match="缺少可用候选"):
        plan(llm, base_days=[] if revision else None, scope_day_indexes=[0] if revision else [])
    assert llm.calls[0]["prompt_name"] == ("revision" if revision else "planner")


def test_known_ticket_meal_and_shared_transfer_costs_have_one_group_basis():
    """双人门票100=>200、无来源餐饮75=>150、共享车费40不乘人，预算仅汇总一次。"""
    items = [item(), item("meal", title="午餐：餐厅待选择", evidence_ids=[], start="2026-11-06T12:00", end="2026-11-06T13:00", cost=75),
             item("transfer", title="接驳", evidence_ids=[], start="2026-11-06T13:00", end="2026-11-06T14:00", cost=40)]
    llm = CaptureLLM(PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": items}]))
    result = plan(llm)
    assert [activity.cost for activity in result.days[0].items] == [200, 150, 40]
    payload = llm.calls[0]["payload"]
    assert payload["candidate_pois"][0]["ticket_cost_group"] == 200
    assert payload["cost_currency"] == "CNY" and payload["cost_scope"] == "group"
    budget = build_budget(request(), result.days, None, None)
    assert (budget.tickets, budget.meals, budget.local_transport) == (200, 150, 40)


def test_unknown_ticket_is_reserved_with_explicit_incomplete_budget():
    """未知票价不采纳模型猜价，按人数预留预算并明确待核实。"""
    llm = CaptureLLM(PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": [item(cost=999)]}]))
    result = plan(llm, research=ResearchResult(pois=[PoiInfo(name="候选景点", evidence_id="ev_poi")]))
    activity = result.days[0].items[0]
    assert activity.cost == 120 and "门票估算预留" in activity.cost_note
    assert any("票价待核验" in reason and "已计入估算预留" in reason for reason in build_budget(request(), result.days, None, None).incomplete_reasons)


def test_budget_only_refusal_gets_one_bounded_baseline_attempt_without_changing_limit():
    class Model(CaptureLLM):
        def invoke_json(self,**task):
            self.calls.append(task)
            return PlanOut(error='预算不足') if len(self.calls)==1 else PlanOut(days=[
                {'day_index':0,'date':'2026-11-06','items':[item()]}])
    req=TripRequirements.model_validate({**request().model_dump(mode='json'),'budget_mode':'known','budget':1})
    model=Model(None)
    result=plan(model,req=req)
    assert len(model.calls)==2 and 'budget_baseline_instruction' in model.calls[1]['payload']
    assert req.budget==1 and result.days[0].items[0].cost>req.budget


def test_sight_cost_cannot_use_unrelated_or_missing_evidence():
    """金额规范化需要唯一候选证据，未引用本轮候选时拒绝生成。"""
    llm = CaptureLLM(PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": [item(evidence_ids=["fake"])]}]))
    with pytest.raises(ModelOutputError) as error:
        plan(llm)
    assert error.value.code == "planner_poi_reference_invalid"


def test_existing_locked_price_is_not_repriced():
    """锁定活动按原金额保留，新增的候选价格不应擅自替换它。"""
    old = ItineraryItem.model_validate(item(cost=95, locked=True, cost_note="用户锁定价格"))
    base = DayPlan(day_index=0, date=old.start.date(), items=[old], window_start=old.start, window_end=old.end)
    llm = CaptureLLM(PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": [item(cost=1, locked=True)]}]))
    result = plan(llm, base_days=[base], scope_day_indexes=[0])
    assert result.days[0].items[0].cost == 95 and result.days[0].items[0].cost_note == "用户锁定价格"


def test_meal_cannot_turn_poi_reference_into_verified_menu_price():
    """借用景点引用不构成菜单证据，餐饮金额与事实类型都应保持统一估算口径。"""
    meal = item("meal", cost=999, fact_type="tool_fact")
    llm = CaptureLLM(PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": [meal]}]))
    result = plan(llm)
    activity = result.days[0].items[0]
    assert activity.cost == 150 and activity.fact_type.value == "model_estimate"


def test_one_policy_controls_memory_planning_and_validation(monkeypatch):
    """修改唯一策略源后，记忆解释、模型输入、离线规划和核验不需要各自同步数字。"""
    monkeypatch.setitem(PACE_SIGHTS, "balanced", 1)
    req = request()
    effects = interpret_effects(MemoryResult(task="planner", constraints=[_hit("pace", "balanced")]), req)
    assert effects.max_sights_per_day == effective_sights_limit("balanced") == 1
    llm = CaptureLLM(PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": [item()]}]))
    result = plan(llm)
    assert llm.calls[0]["payload"]["max_sights_per_day"] == 1
    doubled = result.days[0].model_copy(deep=True)
    doubled.items.append(doubled.items[0].model_copy(update={"id": "another", "start": datetime(2026, 11, 6, 11), "end": datetime(2026, 11, 6, 12)}))
    issues = validate_itinerary(req, [doubled], BudgetBreakdown(), [])
    assert any(issue.code == "pace_capacity_exceeded" for issue in issues)
    offline = Settings(_env_file=None, offline_demo=True)
    offline_result = PlannerAgent(offline, None).plan(req=req,
        research=ResearchResult(pois=[PoiInfo(name="景点一"), PoiInfo(name="景点二")]),
        outbound=TransportOption(), inbound=TransportOption(),
        windows={0: (datetime(2026, 11, 6, 8), datetime(2026, 11, 6, 20))},
        base_days=None, scope_day_indexes=[], instruction="", runtime=None)
    assert sum(activity.type.value == "sight" for activity in offline_result.days[0].items) <= 1


def test_validator_gets_memory_and_relevant_field_level_evidence():
    """核验收到具体路线耗时和未执行设施限制，同时不收到无关原始响应。"""
    req = request()
    activity = ItineraryItem.model_validate(item(location={"name": "候选景点"}))
    req.hotel.name = "酒店"
    day = DayPlan(day_index=0, date=activity.start.date(), items=[activity], window_start=activity.start, window_end=activity.end)
    evidence = [Evidence(id="ev_poi", kind="poi", payload={"indoor": True, "closed_weekdays": [1], "ticket_price": 100,
                                                           "raw_vendor_response": "不应传递"}),
                Evidence(id="ev_route", kind="route", fact_type="tool_fact", payload={"matrix": {
                    "酒店|候选景点": {"minutes": 40, "fact_type": "model_estimate", "raw_vendor_response": "不应传递"},
                    "无关地点|另一个地点": {"minutes": 500}}, "legs": []}),
                Evidence(id="unrelated", kind="poi", payload={"name": "不相关"})]
    context = MemoryResult(task="validator", constraints=[_hit("accessibility", "轮椅通行")]).model_dump(mode="json")
    effects = interpret_effects(MemoryResult.model_validate(context), req).as_dict()
    llm = CaptureLLM(IssuesOut())
    ValidatorAgent(Settings(_env_file=None, offline_demo=False), llm).validate(
        req=req, days=[day], budget=BudgetBreakdown(), evidence=evidence,
        windows={0: (day.window_start, day.window_end)}, base_days=None, scope_day_indexes=[], runtime=None,
        memory_context=context, memory_effects=effects)
    payload = llm.calls[0]["payload"]
    assert payload["memory_context"] == context and payload["memory_effects"] == effects
    assert effects["applied"][0]["target"] == "unapplied"
    by_id = {ev["id"]: ev for ev in payload["evidence"]}
    assert by_id["ev_poi"]["payload"]["closed_weekdays"] == [1]
    assert by_id["ev_route"]["payload"]["matrix"] == {"酒店|候选景点": {"minutes": 40, "fact_type": "model_estimate"}}
    assert "unrelated" not in by_id and "不应传递" not in json.dumps(payload, ensure_ascii=False)


def test_workflow_passes_fresh_memory_into_validator(service, monkeypatch):
    """经过整条离线业务链验证记忆接线，避免仅调用核验类时有字段、实际工作流却漏传。"""
    from tests.helpers import FULL_REQ, planned_trip
    captured = []
    original = ValidatorAgent.validate

    def capture(self, **kwargs):
        captured.append(kwargs)
        return original(self, **kwargs)

    monkeypatch.setattr(ValidatorAgent, "validate", capture)
    record = service.memory.save_direct(key="accessibility", value="轮椅通行", strength="constraint", source_text="", trip_id=None)
    planned_trip(service, FULL_REQ)
    assert captured
    assert record.id in {hit["memory_id"] for hit in captured[-1]["memory_context"]["constraints"]}
    assert any(effect["target"] == "unapplied" for effect in captured[-1]["memory_effects"]["applied"])


def test_live_prompt_check_stops_after_service_authentication_failure(capsys):
    """鉴权失败不等于语义失败，更不能继续四例重复请求后假装完成效果评测。"""
    from app.errors import AppError
    from scripts.prompt_check import run_checks

    class UnavailableLLM:
        """模拟服务级错误，检查验收器的停止边界而不连接模型服务。"""
        calls = 0

        def invoke_json(self, **kwargs):
            self.calls += 1
            raise AppError("不展示服务端原文", code="llm_call_failed", status_code=502)

    llm = UnavailableLLM()
    assert run_checks(llm) == 2 and llm.calls == 1
    assert "验收未完成" in capsys.readouterr().out


def test_live_prompt_cases_detect_wrong_scope_and_fake_success(capsys):
    """检查验收条件确实拒绝字段注入、错误修改范围和无障碍假成功。"""
    from scripts.prompt_check import cases, valid_revision
    checks = {case["id"]: case for case in cases()}
    assert not checks["partial_update"]["check"](LLMDecision(requirements_patch={"travelers": {"adults": 1, "children": 1}}))
    bad = PlanOut(days=[{"day_index": 0, "date": "2026-11-06", "items": []}])
    assert not valid_revision(bad)
    assert not checks["unverified_accessibility"]["check"](IssuesOut())
