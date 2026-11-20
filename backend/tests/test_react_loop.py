"""有边界 ReAct 与返工路由的针对性回归；模型与地图均为本地替身。"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.agents.react import ReactAction, ReactBudget, run_react
from app.domain.issues import describe_route, fingerprint_set, repair_target
from app.domain.models import (
    FactType,
    GeoPoint,
    PoiInfo,
    Severity,
    Trip,
    TripRequirements,
    ValidationIssue,
)
from app.tools.adapters import create_amap_tools
from app.tools.base import RunContext
from tests.helpers import FULL_REQ, create_trip
from app.config import Settings


class FakeLLM:
    """按顺序返回动作，并记录每轮实际发送的 payload。"""

    available = True

    def __init__(self, actions):
        self.actions = list(actions)
        self.payloads = []

    def invoke_action(self, **kwargs):
        self.payloads.append(kwargs["payload"])
        return self.actions.pop(0)


class FakeAmap:
    """只实现查询工具需要的只读方法，不访问网络。"""

    source_url = ""

    def __init__(self, pois):
        self.pois = pois
        self.calls = 0

    def poi_search(self, keywords, city, *, limit=10):
        self.calls += 1
        return list(self.pois[:limit])


def poi(name="西湖", open_time="08:00", close_time="17:30") -> PoiInfo:
    return PoiInfo(name=name, category="风景名胜", location=GeoPoint(name=name, lat=30.2, lon=120.1),
                   open_time=open_time, close_time=close_time, ticket_price=0.0,
                   source_name="高德地图 POI", fact_type=FactType.TOOL_FACT)


def runtime(repo) -> RunContext:
    req = TripRequirements.model_validate(FULL_REQ)
    trip = repo.create_trip(Trip(requirements=req))
    repo.create_run("run_react", trip.id, "real", "v2")
    settings = Settings(_env_file=None, offline_demo=False, llm_api_key="")
    return RunContext(repo, trip.id, "run_react", settings=settings)


def test_react_executes_tool_reads_observation_then_decides(repo):
    """至少完成一次“选择工具 → 执行 → 读取 observation → 下一步决定”。"""
    rt = runtime(repo)
    amap = FakeAmap([poi()])
    tools = create_amap_tools(amap, lambda: TripRequirements.model_validate(FULL_REQ), trip_id=rt.trip_id)
    llm = FakeLLM([
        ReactAction(action="call_tool", tool="amap_poi_search", arguments={"keywords": "西湖", "limit": 3},
                    reason="先补查景点开放时间"),
        ReactAction(action="finish", status="completed", summary="已补齐开放时间"),
    ])
    result = run_react(llm=llm, runtime=rt, agent="research", prompt_name="research_react",
                       goal="补查景点开放时间", mode="补查", tools={"amap_poi_search": tools["amap_poi_search"]},
                       hard_constraints={"destination_city": "杭州"}, budget=ReactBudget(max_rounds=4, max_tool_calls=4))
    assert result.status == "completed" and result.rounds == 2 and result.tool_calls == 1
    assert result.observations[0].ok and result.observations[0].source == "高德地图 POI"
    assert "1 条结果" in result.observations[0].summary
    # 第二轮输入确实带回了结构化 observation，而不是只有一句“继续”。
    second = llm.payloads[1]["action_log"]
    assert second[0]["action"] == "call_tool"
    assert second[1]["observation"]["ok"] is True
    assert llm.payloads[0]["available_tools"][0]["name"] == "amap_poi_search"
    # 不记录、不发送模型内部思维链。
    assert "thought" not in llm.payloads[1]
    assert amap.calls == 1


def test_duplicate_tool_query_is_rejected_without_becoming_new_evidence(repo):
    rt = runtime(repo)
    amap = FakeAmap([poi()])
    tools = create_amap_tools(amap, lambda: TripRequirements.model_validate(FULL_REQ), trip_id=rt.trip_id)
    same = {"keywords": "西湖", "limit": 3}
    llm = FakeLLM([
        ReactAction(action="call_tool", tool="amap_poi_search", arguments=same),
        ReactAction(action="call_tool", tool="amap_poi_search", arguments=same),
        ReactAction(action="finish", status="evidence_insufficient", summary="相同查询没有新增信息"),
    ])
    result = run_react(llm=llm, runtime=rt, agent="research", prompt_name="research_react", goal="补查",
                       mode="补查", tools={"amap_poi_search": tools["amap_poi_search"]},
                       hard_constraints={}, budget=ReactBudget(max_rounds=4, max_tool_calls=4))
    assert amap.calls == 1 and result.tool_calls == 1
    assert result.observations[1].error_code == "duplicate_tool_query"
    assert result.status == "evidence_insufficient"


def test_tool_call_budget_stops_the_loop(repo):
    rt = runtime(repo)
    amap = FakeAmap([poi()])
    tools = create_amap_tools(amap, lambda: TripRequirements.model_validate(FULL_REQ), trip_id=rt.trip_id)
    llm = FakeLLM([
        ReactAction(action="call_tool", tool="amap_poi_search", arguments={"keywords": "西湖"}),
        ReactAction(action="call_tool", tool="amap_poi_search", arguments={"keywords": "灵隐寺"}),
        ReactAction(action="finish", status="completed", summary="不应到达这里"),
    ])
    result = run_react(llm=llm, runtime=rt, agent="research", prompt_name="research_react", goal="补查",
                       mode="补查", tools={"amap_poi_search": tools["amap_poi_search"]},
                       hard_constraints={}, budget=ReactBudget(max_rounds=5, max_tool_calls=1))
    assert result.tool_calls == 1 and result.status == "budget_exhausted"
    assert "次数" in result.stopped_reason
    assert amap.calls == 1


def test_research_react_fill_writes_back_only_returned_fields(repo):
    """补查结果只写回工具真正返回的字段，并生成新的资料证据。"""
    from app.agents.research import ResearchAgent, ResearchResult
    settings = Settings(_env_file=None, offline_demo=False, llm_api_key="", amap_api_key="test")
    req = TripRequirements.model_validate(FULL_REQ)
    trip = repo.create_trip(Trip(requirements=req))
    repo.create_run("run_fill", trip.id, "real", "v2")
    rt = RunContext(repo, trip.id, "run_fill", settings=settings)
    amap = FakeAmap([poi(open_time="08:00", close_time="17:30")])
    agent = ResearchAgent(settings, None, amap)
    result = ResearchResult(pois=[PoiInfo(name="西湖", category="风景名胜",
                                          location=GeoPoint(name="西湖", lat=30.2, lon=120.1))])
    llm = FakeLLM([
        ReactAction(action="call_tool", tool="amap_poi_search", arguments={"keywords": "西湖"}),
        ReactAction(action="finish", status="completed", summary="补到开放时间"),
    ])
    react = agent.react_fill(req, rt, result, llm)
    assert react is not None and react.status == "completed"
    assert result.pois[0].open_time == "08:00" and result.pois[0].close_time == "17:30"
    assert result.pois[0].evidence_id
    assert any(evidence.kind == "poi" for evidence in result.evidence)


def test_react_rejects_tools_outside_the_role_whitelist(repo):
    rt = runtime(repo)
    llm = FakeLLM([
        ReactAction(action="call_tool", tool="run_arbitrary_code", arguments={}),
        ReactAction(action="finish", status="tool_unavailable", summary="没有该能力"),
    ])
    result = run_react(llm=llm, runtime=rt, agent="research", prompt_name="research_react", goal="补查",
                       mode="补查", tools={"amap_poi_search": object()}, hard_constraints={})
    assert result.observations[0].error_code == "tool_role_forbidden"
    assert result.tool_calls == 0 and result.status == "tool_unavailable"


def test_issue_routing_separates_proven_conflicts_from_missing_evidence():
    """已证实冲突与证据缺失分别路由，不把“可能”当“一定”。"""
    missing = ValidationIssue(code="sight_without_evidence", severity=Severity.ERROR, message="缺资料")
    proven = ValidationIssue(code="poi_closed_weekday", severity=Severity.ERROR, message="闭馆")
    overlap = ValidationIssue(code="item_overlap", severity=Severity.ERROR, message="时间重叠", fixable=True)
    user = ValidationIssue(code="latest_return_date_mismatch", severity=Severity.ERROR, message="最晚到家不在返程日")
    from app.domain.issues import route_issues
    route_issues([missing, proven, overlap, user])
    assert missing.owner == "research" and missing.evidence_state == "missing"
    assert proven.owner == "research" and proven.evidence_state == "proven"
    assert overlap.owner == "planner" and overlap.category == "sequence"
    assert user.owner == "user" and user.requires_user_decision is True
    # 只有缺证据、不可自动修复的问题不应触发返工。
    assert repair_target([missing]) == "none"
    route = describe_route([missing, overlap])
    assert route["target"] == "planner" and route["missing_evidence"] == 1


def test_repair_target_prefers_user_decision_and_dedupes_fingerprints():
    first = ValidationIssue(code="budget_exceeded", severity=Severity.ERROR, message="超预算 ¥100", fixable=True)
    second = ValidationIssue(code="item_overlap", severity=Severity.ERROR, message="重叠", fixable=True)
    from app.domain.issues import route_issues
    route_issues([first, second])
    assert repair_target([first, second]) in {"transport", "planner"}
    assert fingerprint_set([first, second]) == fingerprint_set([first.model_copy(deep=True),
                                                                second.model_copy(deep=True)])
    decided = ValidationIssue(code="time_window_invalid", severity=Severity.ERROR, message="窗口冲突")
    route_issues([decided])
    assert repair_target([decided]) == "user"


def test_transport_only_repair_patches_system_items_without_replanning(service):
    """交通问题路由回交通模块；条款没变时只替换系统条目，模型安排保持不变。"""
    allowed = service.create_trip(message="", requirements=dict(FULL_REQ))
    trip_id = allowed["trip"]["id"]
    waiting = service.respond(trip_id, "confirm", {})
    assert waiting["pending_action"]["type"] == "plan_confirmation"
    state = service.workflow.get_state(trip_id)
    assert state["days"] and state["outbound"] and state["inbound"]
    days_before = [dict(day) for day in state["days"]]
    model_titles = [item["title"] for day in days_before for item in day["items"]
                    if item["type"] in {"sight", "meal"}]
    patched = service.workflow.repair_node({**state, "repair_target": "transport",
                                            "repair_issues": [{"code": "intercity_transfer_unverified"}]})
    assert patched["repair_target"] == "revalidate"
    days_after = patched["days"]
    model_titles_after = [item["title"] for day in days_after for item in day["items"]
                          if item["type"] in {"sight", "meal"}]
    assert model_titles_after == model_titles
    # 系统交通条目仍在，且门到门时间来自同一份计算。
    transport_titles = [item["title"] for day in days_after for item in day["items"]
                        if item["type"] == "transport"]
    assert transport_titles
    assert all(item["system"] for day in days_after for item in day["items"]
               if item["type"] in {"transport", "hotel"})
