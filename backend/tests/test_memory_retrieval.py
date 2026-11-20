"""阶段 3.2 回归：适用性、两路检索、覆盖规则与暂停恢复后的真实输入。"""

from datetime import timedelta

import pytest
from pydantic import ValidationError

from app.agents.coordinator import CoordinatorAgent, LLMDecision, apply_requirements_patch
from app.agents.planner import PlannerAgent, PlanOut
from app.domain.models import Trip, TripRequirements, TripStage, TransportOption, now_local
from app.errors import ModelOutputError
from app.memory import MemoryService
from app.memory.context import build_query, extract_travel_context
from app.memory.contracts import MemoryContext, MemoryQuery
from app.agents.research import ResearchResult
from app.tools.memory import create_memory_search_tool
from tests.helpers import FULL_REQ, planned_trip


def save(memory, key="interest", value="博物馆", **kwargs):
    """通过正式保存入口建立真实记录，检索测试同样经过生命周期校验。"""
    return memory.save_direct(key=key, value=value, source_text="用户明确保存", trip_id=None, **kwargs)


def ids(hits):
    """比较稳定引用，避免测试依赖同分记录的随机 ID 排序。"""
    return {hit.memory_id for hit in hits}


def test_conditions_unknown_mismatch_and_match_are_distinct(repo):
    """未知条件只作候选，已知不匹配直接排除，匹配后才进入偏好或限制通路。"""
    memory = MemoryService(repo)
    soft = save(memory, conditions={"party": "with_parents"})
    hard = save(memory, key="mobility_stairs", value="避免楼梯", strength="constraint",
                conditions={"party": "with_parents", "purpose": "leisure"})
    unknown = memory.search(MemoryQuery(task="planner"))
    assert unknown.preferences == unknown.constraints == []
    assert ids(unknown.needs_context) == {soft.id, hard.id}
    assert len(unknown.questions) == 1 and "旅行目的" in unknown.questions[0]
    solo = memory.search(MemoryQuery(task="planner", context=MemoryContext(conditions={"party": "solo"})))
    assert solo.needs_context == solo.preferences == solo.constraints == []
    matched = memory.search(MemoryQuery(task="planner", context=MemoryContext(
        conditions={"party": "with_parents", "purpose": "leisure"})))
    assert ids(matched.preferences) == {soft.id} and ids(matched.constraints) == {hard.id}
    assert matched.questions == []


def test_status_expiry_owner_subject_destination_and_trip_boundaries(repo, monkeypatch):
    """身份在服务端绑定；过滤先于排名，其他旅行和过期/待确认记录不能混入。"""
    memory = MemoryService(repo)
    trip = repo.create_trip(Trip())
    other_trip = repo.create_trip(Trip())
    expected = save(memory, value="当前目的地", scope="destination", scope_value="成都")
    scoped = save(memory, value="当前旅行", scope="trip", scope_value=trip.id)
    save(memory, value="其他目的地", scope="destination", scope_value="西安")
    save(memory, value="其他旅行", scope="trip", scope_value=other_trip.id)
    save(memory, value="同行者偏好", subject="companion")
    memory.propose(key="interest", value="未确认", source_text="", trip_id=None)
    pending = memory.propose(key="interest", value="已拒绝", source_text="", trip_id=None)
    memory.reject(pending.id)
    save(MemoryService(repo, owner_id="other_user"), value="其他用户")
    deadline = now_local() + timedelta(hours=1)
    save(memory, value="已过期", expires_at=deadline)
    monkeypatch.setattr("app.memory.retrieval.now_local", lambda: deadline)
    result = memory.search(MemoryQuery(task="planner", context=MemoryContext(
        trip_id=trip.id, destination_city="成都")))
    assert ids(result.preferences) == {expected.id, scoped.id}
    assert not result.constraints and not result.needs_context


def test_constraints_are_not_cut_by_top_k_or_character_budget(repo):
    """所有适用限制独立返回，普通偏好才受数量和字符预算控制。"""
    memory = MemoryService(repo)
    constraints = [save(memory, key=f"custom_rule_{index}", value=f"明确限制{index}", strength="constraint")
                   for index in range(9)]
    save(memory)
    result = memory.search(MemoryQuery(task="planner", top_k=0, preference_char_budget=0))
    assert ids(result.constraints) == {record.id for record in constraints}
    assert result.preferences == [] and result.omitted_preferences == 1
    assert result.questions == []


def test_keyword_and_structured_recall_are_explainable(repo):
    """属性可直接读，中文二元词项可召回自定义属性；无关查询不强行补满 Top-K。"""
    memory = MemoryService(repo)
    custom = save(memory, key="custom_activity", value="喜欢参观博物馆")
    transport = save(memory, key="transport_seat", value="靠窗")
    save(memory, key="custom_food", value="清淡饮食")
    lexical = memory.search(MemoryQuery(text="博物馆"))
    assert ids(lexical.preferences) == {custom.id}
    assert "查询词项匹配（BM25）" in lexical.preferences[0].reasons
    structured = memory.search(MemoryQuery(task="transport"))
    assert ids(structured.preferences) == {transport.id}
    assert "任务属性匹配" in structured.preferences[0].reasons
    assert memory.search(MemoryQuery(text="天文台")).preferences == []
    assert ids(memory.search(MemoryQuery(keys=["custom_activity"])).preferences) == {custom.id}


def test_preference_budget_uses_complete_hit_and_records_omissions(repo):
    """预算计算包含来源和引用，不能只按偏好正文长度估计实际传输大小。"""
    memory = MemoryService(repo)
    save(memory)
    save(memory, value="自然景观")
    unlimited = memory.search(MemoryQuery(task="planner", preference_char_budget=20000))
    assert len(unlimited.preferences) == 2
    cost = len(unlimited.preferences[0].model_dump_json())
    limited = memory.search(MemoryQuery(task="planner", preference_char_budget=cost))
    assert len(limited.preferences) == 1 and limited.omitted_preferences == 1
    assert limited.preference_char_count <= cost
    assert memory.search(MemoryQuery(task="planner", top_k=1)).omitted_preferences == 1


def test_current_choice_overrides_soft_preference_without_changing_memory(repo):
    """缺省节奏不覆盖长期偏好；本次明确选择只改变检索结果，不写回原记忆。"""
    memory = MemoryService(repo)
    original = save(memory, key="pace", value="轻松节奏")
    req = TripRequirements()
    assert ids(memory.search(build_query(req, trip_id="t", task="planner")).preferences) == {original.id}
    updated = apply_requirements_patch(req, {"pace": "intensive"})
    result = memory.search(build_query(updated, trip_id="t", task="planner"))
    assert result.preferences == [] and ids(result.overridden) == {original.id}
    assert result.questions == [] and updated.preference_overrides == {"pace": "intensive"}
    assert memory.get(original.id).model_dump() == original.model_dump()
    assert memory.history(original.id) == []


@pytest.mark.parametrize("patch", [{"interests": 42}, {"allowed_modes": 42}, {"preference_overrides": 42}])
def test_invalid_explicit_fields_are_reported_as_requirements_errors(patch):
    """覆盖标记建立在合法需求字段上，不能让格式错误逃逸为内部拼接异常。"""
    with pytest.raises(ModelOutputError) as caught:
        apply_requirements_patch(TripRequirements(), patch)
    assert caught.value.code == "requirements_patch_invalid"


def test_hard_conflict_is_reported_with_original_reference(repo):
    """本次选择不能静默覆盖限制；已知节奏别名归一，其他不同表述保持待澄清。"""
    memory = MemoryService(repo)
    record = save(memory, key="pace", value="轻松节奏", strength="constraint")
    matched = memory.search(MemoryQuery(task="planner", context=MemoryContext(overrides={"pace": "relaxed"})))
    assert matched.questions == []
    conflict = memory.search(MemoryQuery(task="planner", context=MemoryContext(overrides={"pace": "intensive"})))
    assert ids(conflict.constraints) == {record.id}
    assert conflict.conflicts[0].memory_ids == [record.id]
    assert conflict.conflicts[0].current_value == "intensive" and conflict.questions
    assert memory.get(record.id).value == "轻松节奏"


def test_more_specific_soft_scope_wins_but_hard_scopes_require_reconciliation(repo):
    """单值偏好可按范围取更具体项，同时适用的硬限制不能据范围静默丢弃。"""
    memory = MemoryService(repo)
    global_soft = save(memory, key="pace", value="轻松节奏")
    conditional = save(memory, key="pace", value="适中节奏", conditions={"party": "with_parents"})
    local = save(memory, key="pace", value="紧凑节奏", scope="destination", scope_value="成都")
    query = MemoryQuery(task="planner", context=MemoryContext(destination_city="成都", conditions={"party": "with_parents"}))
    result = memory.search(query)
    assert ids(result.preferences) == {local.id}
    assert ids(result.overridden) == {global_soft.id, conditional.id}
    save(memory, key="diet", value="不吃辣", strength="constraint")
    second = save(memory, key="diet", value="只吃微辣", strength="constraint", scope="destination", scope_value="成都")
    assert any(second.id in conflict.memory_ids for conflict in memory.search(query).conflicts)


def test_applicable_constraint_suppresses_competing_soft_preferences(repo):
    """同属性明确限制已确定，普通偏好间的分歧不应再造成无意义补问。"""
    memory = MemoryService(repo)
    hard = save(memory, key="pace", value="轻松节奏", strength="constraint")
    save(memory, key="pace", value="适中节奏", conditions={"party": "with_parents"})
    save(memory, key="pace", value="紧凑节奏", conditions={"purpose": "leisure"})
    result = memory.search(MemoryQuery(task="planner", context=MemoryContext(
        conditions={"party": "with_parents", "purpose": "leisure"})))
    assert ids(result.constraints) == {hard.id}
    assert result.preferences == [] and len(result.overridden) == 2
    assert result.questions == []


def test_metadata_and_updated_versions_are_read_without_cache(repo):
    """命中引用真实当前版本与来源，编辑历史不参与检索；删除后立即无结果。"""
    memory = MemoryService(repo)
    original = save(memory)
    query = MemoryQuery(task="planner")
    hit = memory.search(query).preferences[0]
    assert hit.source.kind == "user_direct" and hit.source.text == original.source_text
    assert hit.memory_id == original.id and hit.version == original.version
    revised = memory.update(original.id, expected_version=original.version, value="自然景观")
    current = memory.search(query).preferences[0]
    assert current.version == revised.version and current.value == "自然景观"
    assert current.source.kind == "user_edit"
    assert memory.delete(original.id) and not memory.search(query).preferences


@pytest.mark.parametrize("message,expected", [
    ("这次带父母去度假", {"party": "with_parents", "purpose": "leisure"}),
    ("我一个人出行，是出差", {"party": "solo", "purpose": "business"}),
    ("这次两个成年人", {}),
    ("请记住，我带父母时喜欢轻松节奏", {}),
    ("如果带孩子就少走路", {}),
    ("这次不是带父母", {}),
    ("带父母，和朋友", {}),
])
def test_context_extraction_does_not_guess(message, expected):
    """离线辅助识别只提取明确场景，不把人数、假设或冲突当作已知条件。"""
    assert extract_travel_context(message) == expected


def test_context_and_explicit_choices_survive_reload_and_sparse_message_edits(service):
    """需求门暂停期间用消息修改预算，不应把模型默认节奏复制为用户选择。"""
    requirements = {key: value for key, value in FULL_REQ.items() if key not in {"pace", "interests"}}
    created = service.create_trip(message="这次带父母去度假", requirements=requirements)
    trip_id = created["trip"]["id"]
    assert created["requirements"]["preference_overrides"] == {}
    edited = service.send_message(trip_id, "预算改为7000元")
    assert edited["requirements"]["budget"] == 7000
    reloaded = service.repo.get_trip(trip_id).requirements
    assert reloaded.travel_context.party == "with_parents" and reloaded.travel_context.purpose == "leisure"
    assert reloaded.destination_city == FULL_REQ["destination_city"]
    assert reloaded.preference_overrides == {}


def test_unknown_hard_condition_blocks_planning_then_allows_explicit_answer(service):
    """限制可能适用时先询问；明确当前条件后重新检索，不继续使用未知候选。"""
    save(service.memory, key="mobility_stairs", value="避免楼梯", strength="constraint",
         conditions={"party": "with_parents"})
    created = service.create_trip(message="", requirements=FULL_REQ)
    trip_id = created["trip"]["id"]
    assert created["pending_action"]["type"] == "clarification"
    assert "同行场景" in str(created["pending_action"])
    assert not service.workflow.get_state(trip_id)["pois"]
    answered = service.send_message(trip_id, "这次带父母去")
    answered = service.execute_conditions(trip_id)
    assert answered["pending_action"]["type"] == "plan_confirmation"
    context = service.workflow.get_state(trip_id)["memory_context"]
    assert len(context["constraints"]) == 1 and context["needs_context"] == []


def test_constraint_added_during_pause_is_checked_before_tools_and_planner(service, monkeypatch):
    """需求确认期间新增相反限制，恢复应先澄清，不能继续查交通或生成草案。"""
    created = service.create_trip(message="", requirements=FULL_REQ)
    trip_id = created["trip"]["id"]
    save(service.memory, key="pace", value="紧凑节奏", strength="constraint")

    def forbidden_plan(*args, **kwargs):
        """若被调用即表明冲突门没有生效。"""
        pytest.fail("conflicting memory reached planner")

    monkeypatch.setattr(PlannerAgent, "plan", forbidden_plan)
    resumed = service.respond(trip_id, "confirm", {})
    assert resumed["pending_action"]["type"] == "clarification"
    assert service.workflow.get_state(trip_id)["memory_context"]["conflicts"]
    assert not service.workflow.get_state(trip_id)["pois"]


def test_memory_clarification_preserves_original_local_revision(service):
    """局部修改被记忆补问暂停，回答场景后仍只改原来的日期，并保持正式版本不变。"""
    accepted = planned_trip(service)
    trip_id = accepted["trip"]["id"]
    save(service.memory, key="mobility_stairs", value="避免楼梯", strength="constraint",
         conditions={"party": "with_parents"})
    paused = service.send_message(trip_id, "只改第二天，安排室内活动，其他日期别动。")
    paused = service.execute_conditions(trip_id)
    assert paused["pending_action"]["type"] == "clarification"
    deferred = paused["pending_action"]["data"]["deferred_revision"]
    assert deferred["scope_day_indexes"] == [1]
    continued = service.send_message(trip_id, "这次和朋友去旅行")
    continued = service.execute_conditions(trip_id)
    assert continued["pending_action"]["type"] == "proposal_confirmation", continued["pending_action"]
    assert continued["proposal"]["scope_day_indexes"] == [1]
    assert continued["accepted_version"]["id"] == accepted["accepted_version"]["id"]


@pytest.mark.parametrize("change", ["update", "expire"])
def test_planner_reads_updated_or_expired_memory_after_pause(service, monkeypatch, change):
    """观察真正交给规划器的输入，覆盖编辑版本更新及自然过期，而非仅测查询函数。"""
    future = now_local() + timedelta(hours=1)
    original = save(service.memory, value="博物馆", expires_at=future)
    requirements = {key: value for key, value in FULL_REQ.items() if key != "interests"}
    created = service.create_trip(message="", requirements=requirements)
    if change == "update":
        revised = service.memory.update(original.id, expected_version=original.version, value="自然景观")
    else:
        monkeypatch.setattr("app.memory.retrieval.now_local", lambda: future)
    captured = []
    actual = PlannerAgent.plan

    def observe(self, **kwargs):
        """只观察参数，实际规划仍使用原离线路径。"""
        captured.append(kwargs["memory_context"])
        return actual(self, **kwargs)

    monkeypatch.setattr(PlannerAgent, "plan", observe)
    resumed = service.respond(created["trip"]["id"], "confirm", {})
    assert resumed["pending_action"]["type"] == "plan_confirmation" and captured
    if change == "update":
        assert all(result["preferences"][0]["version"] == revised.version for result in captured)
        assert all(result["preferences"][0]["value"] == "自然景观" for result in captured)
    else:
        assert all(result["preferences"] == [] for result in captured)


def test_search_api_uses_persisted_context_and_is_read_only(client):
    """搜索文本不改变旅行条件；接口不能选择所有者或冒充适用场景。"""
    service = client.app.state.service
    created = service.create_trip(message="", requirements=FULL_REQ)
    trip_id = created["trip"]["id"]
    record = save(service.memory, conditions={"party": "with_parents"})
    before = service.memory.get(record.id).model_dump()
    request = {"trip_id": trip_id, "task": "planner", "query": "带父母去博物馆"}
    response = client.post("/api/memory/search", json=request)
    assert response.status_code == 200
    assert response.json()["preferences"] == []
    assert response.json()["needs_context"][0]["memory_id"] == record.id
    assert service.memory.get(record.id).model_dump() == before
    for extra in ({"owner_id": "other_user"}, {"conditions": {"party": "with_parents"}}, {"top_k": -1}):
        assert client.post("/api/memory/search", json={**request, **extra}).status_code == 422
    assert client.post("/api/memory/search", json={"trip_id": "missing"}).status_code == 404


def test_tool_binds_context_and_reads_current_requirements(repo):
    """@tool 只暴露任务/查询，身份和旅行条件由宿主闭包控制；后续调用仍读取最新需求。"""
    memory = MemoryService(repo)
    record = save(memory, conditions={"party": "with_parents"})
    current = [TripRequirements()]
    search = create_memory_search_tool(memory, "trip_bound", lambda: current[0])
    assert set(search.args) == {"task", "query"}
    assert search.invoke({"task": "planner"})["preferences"] == []
    current[0] = apply_requirements_patch(current[0], {"travel_context": {"party": "with_parents"}})
    assert search.invoke({"task": "planner"})["preferences"][0]["memory_id"] == record.id
    with pytest.raises(ValidationError):
        MemoryQuery.model_validate({"owner_id": "other_user"})


def test_real_agent_payloads_keep_structured_memory(settings):
    """替换模型边界，验证真实协调/规划路径传递结构化引用，不产生网络调用。"""
    class CaptureLLM:
        """只记录 payload，并返回可识别的结构化回复。"""
        available = True

        def __init__(self):
            self.payloads = []

        def invoke_json(self, **kwargs):
            self.payloads.append(kwargs["payload"])
            if kwargs["schema"] is LLMDecision:
                return LLMDecision(requirements_patch={"travel_context": {"party": "with_parents"}})
            return PlanOut(summary="资料不足", days=[], error="测试结束")

    settings.offline_demo = False
    llm = CaptureLLM()
    context = {"task": "planner", "constraints": [], "preferences": [{"memory_id": "m", "version": 3}]}
    req = TripRequirements.model_validate(FULL_REQ)
    decision = CoordinatorAgent(settings, llm).decide(
        req=req, message="这次带父母", stage=TripStage.COLLECTING,
        accepted_summary="", runtime=None, memory_context=context,
    )
    assert decision.requirements.travel_context.party == "with_parents"
    with pytest.raises(ModelOutputError, match="测试结束"):
        PlannerAgent(settings, llm).plan(
            req=req, research=ResearchResult(), outbound=TransportOption(), inbound=TransportOption(),
            windows={}, base_days=None, scope_day_indexes=[], instruction="", runtime=None, memory_context=context,
        )
    assert all(payload["memory_context"] == context for payload in llm.payloads)
    assert all("confirmed_preferences" not in payload for payload in llm.payloads)
