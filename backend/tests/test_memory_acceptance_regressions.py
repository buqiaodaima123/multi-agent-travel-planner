"""验收问题的永久回归：限制完整性、含义、交集、锁定票、向量校验与评测门禁。"""

import pytest

from app.domain.models import TransportFilters, TripRequirements
from app.memory.contracts import MemoryQuery, MemoryResult
from app.memory.effects import interpret_effects
from app.memory.ranking import Ranker
from app.memory.retrieval import retrieve
from app.memory.vector import VectorCache, cosine
from app.retrieval.embeddings import EmbeddingContractError, EmbeddingSpec
from app.tools.transport_service import violates_night_filter
from tests.helpers import FULL_REQ, d
from tests.test_memory_effects import _hit, _transport_service
def test_overflowing_constraints_must_not_bypass_conflict_gate(service):
    """超过十二条后，真正与本次选择冲突的限制仍须阻断规划。"""
    for index in range(12):
        service.memory.save_direct(key=f"diet_rule_{index:02}", value=f"限制{index}",
                                   strength="constraint", source_text="", trip_id=None)
    blocked = service.memory.save_direct(key="pace", value="紧凑节奏", strength="constraint",
                                         source_text="", trip_id=None)
    created = service.create_trip(message="", requirements=FULL_REQ)
    state = service.workflow.get_state(created["trip"]["id"])
    result = state["memory_context"]
    assert result["constraints_omitted"] == 0
    assert created["pending_action"]["type"] == "clarification", {
        "actual_stage": created["pending_action"]["type"],
        "blocked_id_returned": any(hit["memory_id"] == blocked.id for hit in result["constraints"]),
        "conflicts": result["conflicts"],
    }


@pytest.mark.parametrize("key,value,field,expected", [
    ("transport", "只接受夜间航班", "avoid_night", False),
    ("transport", "不要求直达", "max_transfers", None),
    ("transport", "夜班可以接受", "avoid_night", False),
])
def test_constraint_parser_does_not_invert_user_meaning(key, value, field, expected):
    """确定性规则不能只看关键词出现就执行其反义限制。"""
    result = MemoryResult(task="transport", constraints=[_hit(key, value)])
    effects = interpret_effects(result, TripRequirements())
    assert getattr(effects.filters, field) == expected, effects.as_dict()


def test_independent_transfer_constraints_are_intersected():
    """不同细属性的限制应取交集，后处理的少换乘不能放宽直达限制。"""
    result = MemoryResult(task="transport", constraints=[
        _hit("transport_a_direct", "直达"), _hit("transport_z_transfers", "少换乘"),
    ])
    effects = interpret_effects(result, TripRequirements())
    assert effects.filters.max_transfers == 0, effects.as_dict()


def test_purchased_ticket_reports_conflict_with_memory_filter(tmp_path):
    """锁定票不应被替换，但与记忆限制冲突时必须显式拒绝/澄清。"""
    service = _transport_service(tmp_path)
    req = TripRequirements.model_validate({**FULL_REQ, "purchased": [{
        "direction": "outbound", "mode": "flight", "code": "MU2718",
        "from_station": "哈尔滨太平国际机场", "to_station": "杭州萧山国际机场",
        "depart": d(0) + "T09:20", "arrive": d(0) + "T12:55", "price_total": 2000,
    }]})
    plan, _ = service.search(req, "outbound", filters=TransportFilters(allowed_modes=["train"]))
    assert plan.failures or all(not option.feasible or option.rejection_reasons for option in plan.options), {
        "recommended": plan.recommended_id,
        "modes": [segment.mode for option in plan.options for segment in option.segments],
        "failures": plan.failures,
    }


def test_mismatched_embedding_dimension_is_not_reported_ok(repo, monkeypatch):
    """切换/异常向量维度不能悄悄算零分后报告通道正常。"""
    from app.memory import MemoryService
    memory = MemoryService(repo)
    record = memory.save_direct(key="custom", value="博物馆", source_text="", trip_id=None)
    cache = VectorCache()
    monkeypatch.setattr(cache, "embed", lambda text: (1.0, 0.0))
    monkeypatch.setattr(cache, "get", lambda **kwargs: (1.0, 0.0, 0.0))
    result = retrieve([record], MemoryQuery(text="博物馆"), ranker=Ranker(), vectors=cache)
    assert result.diagnostics.vector_status == "invalid", result.diagnostics.model_dump()
    assert result.diagnostics.vector_error == "embedding_contract_invalid"


def test_purchased_conflict_is_visible_in_complete_workflow(service):
    """整条工作流也应识别“只坐铁路”与已经购买的机票冲突。"""
    service.memory.save_direct(key="transport", value="不坐飞机", strength="constraint",
                               source_text="", trip_id=None)
    requirements = {**FULL_REQ, "purchased": [{
        "direction": "outbound", "mode": "flight", "code": "MU2718",
        "from_station": "哈尔滨太平国际机场", "to_station": "杭州萧山国际机场",
        "depart": d(0) + "T09:20", "arrive": d(0) + "T12:55", "price_total": 2000,
    }]}
    created = service.create_trip(message="", requirements=requirements)
    if created["pending_action"]["type"] == "requirements_confirmation":
        created = service.respond(created["trip"]["id"], "confirm", {})
    assert created["pending_action"]["type"] in {"clarification", "constraint_conflict"}, {
        "actual_stage": created["pending_action"]["type"],
        "effects": created["memory_effects"],
    }


def test_golden_gate_rejects_unexpected_injection(tmp_path):
    """金标准已经判定多返回记录，指标门禁不能依然宣告全部达标。"""
    from tests.memory_eval import Report, run_case
    case = {"id": "unexpected_record", "task": "planner", "memories": [
        {"ref": "wanted", "key": "interest", "value": "博物馆"},
        {"ref": "unexpected", "key": "diet", "value": "不吃辣"},
    ], "expect": {"preferences": ["wanted"]}}
    outcome = run_case(case, tmp_path)
    assert outcome.failures, "precondition: exact golden result must detect the extra record"
    report = Report(outcomes=[outcome])
    ok, _ = report.meets_thresholds()
    assert not ok, {"failures": outcome.failures, "metrics": report.summary()}
    assert report.false_injections == 1


@pytest.mark.parametrize("reverse", [False, True])
def test_constraint_intersections_do_not_depend_on_iteration_order(reverse):
    """细属性可分别保存，但作用于同一执行字段时仍必须取交集。"""
    hits = [_hit("transport_a", "直达"), _hit("transport_b", "少换乘")]
    effects = interpret_effects(MemoryResult(task="transport", constraints=hits[::-1] if reverse else hits), TripRequirements())
    assert effects.filters.max_transfers == 0


def test_empty_mode_intersection_is_unsatisfiable_not_unrestricted(tmp_path):
    """只坐火车与只坐飞机不能被合并为无额外限制，必须返回无可行候选。"""
    from tests.test_memory_effects import _StubProvider, _offer
    hits = [_hit("transport_a", "只坐火车"), _hit("transport_b", "只坐飞机")]
    effects = interpret_effects(MemoryResult(task="transport", constraints=hits), TripRequirements())
    assert effects.filters.allowed_modes == [] and effects.filters.active()
    service = _transport_service(tmp_path)
    service.provider = _StubProvider([_offer("MU1", "flight", 9, 12), _offer("G1", "train", 8, 14)])
    plan, _ = service.search(TripRequirements.model_validate(FULL_REQ), "outbound", filters=effects.filters)
    assert plan.options == [] and plan.failures


def test_night_flight_constraint_does_not_exclude_night_train():
    """限制明确说航班时不能扩大到铁路；没有方式限定的夜班限制才覆盖全部方式。"""
    from tests.test_memory_effects import _offer
    specific = interpret_effects(MemoryResult(task="transport", constraints=[_hit("transport", "不坐夜班航班")]), TripRequirements())
    assert violates_night_filter(_offer("MU1", "flight", 2, 5), specific.filters)
    assert not violates_night_filter(_offer("K1", "train", 2, 5), specific.filters)
    general = interpret_effects(MemoryResult(task="transport", constraints=[_hit("transport", "不坐夜班")]), TripRequirements())
    assert violates_night_filter(_offer("K1", "train", 2, 5), general.filters)


@pytest.mark.parametrize("key,value", [("transport", "尽量直达"), ("transport", "不要求只坐火车"),
                                       ("transport", "只坐高铁"), ("accessibility", "轮椅通行，避免楼梯")])
def test_unknown_or_unverifiable_constraints_remain_explicitly_unapplied(key, value):
    """软措辞不能升级为硬限制，高铁车种和轮椅/楼梯设施尚无执行依据时不假装满足。"""
    effects = interpret_effects(MemoryResult(task="planner", constraints=[_hit(key, value)]), TripRequirements())
    assert not effects.filters.active() and effects.max_sights_per_day is None
    assert effects.applied and all(item.target == "unapplied" for item in effects.applied)


def test_compound_constraint_executes_only_recognized_clauses():
    """并列子句独立翻译并保留未识别部分，不因前一规则匹配就漏掉后面的约束。"""
    effects = interpret_effects(MemoryResult(task="transport", constraints=[
        _hit("transport", "不坐夜班航班，少换乘，座位要安静"),
    ]), TripRequirements())
    assert effects.filters.avoid_night and effects.filters.max_transfers == 1
    assert any(item.target == "unapplied" and "安静" in item.reason for item in effects.applied)


def test_no_flight_does_not_accidentally_forbid_bus(tmp_path):
    """禁止飞机是排除条件，不应扩张成只能坐铁路。"""
    from tests.test_memory_effects import _StubProvider, _offer
    effects = interpret_effects(MemoryResult(task="transport", constraints=[_hit("transport", "不坐飞机")]), TripRequirements())
    assert effects.filters.allowed_modes is None and effects.filters.excluded_modes == ["flight"]
    service = _transport_service(tmp_path)
    service.provider = _StubProvider([_offer("BUS1", "bus", 9, 12), _offer("MU1", "flight", 9, 12)])
    req = TripRequirements.model_validate({**FULL_REQ, "allowed_modes": ["flight", "bus"]})
    plan, _ = service.search(req, "outbound", filters=effects.filters)
    assert plan.options and all(segment.mode == "bus" for option in plan.options for segment in option.segments)


@pytest.mark.parametrize("left,right", [((1.0,), (1.0, 0.0)), ((float("nan"),), (1.0,)),
                                        ((1.0,), (float("inf"),)), ((), ())])
def test_cosine_rejects_invalid_vectors(left, right):
    """向量错维、非有限值和空向量都应显式失败，不能伪装为相似度零。"""
    with pytest.raises(EmbeddingContractError):
        cosine(left, right)
    assert cosine((2.0, 0.0), (5.0, 0.0)) == pytest.approx(1.0)


@pytest.mark.parametrize("change", ["model", "index", "dimension", "text"])
def test_cache_identity_includes_embedding_space_and_text(change):
    """相同记忆版本也不能跨模型、索引版本、维度或待编码文本复用缓存。"""
    class Provider:
        """模拟可切换的提供方，记录实际编码次数。"""
        spec = EmbeddingSpec("model-a", 2, "index-v1")

        def __init__(self):
            self.calls = 0

        def embed(self, text):
            self.calls += 1
            return [1.0] + [0.0] * (self.spec.dimension - 1)

    provider = Provider()
    cache = VectorCache(embedder=provider)
    cache.get(memory_id="m", version=1, text="原文")
    cache.get(memory_id="m", version=1, text="原文")
    assert provider.calls == 1
    if change == "model":
        provider.spec = EmbeddingSpec("model-b", 2, "index-v1")
    elif change == "index":
        provider.spec = EmbeddingSpec("model-a", 2, "index-v2")
    elif change == "dimension":
        provider.spec = EmbeddingSpec("model-a", 3, "index-v1")
    cache.get(memory_id="m", version=1, text="新文" if change == "text" else "原文")
    assert provider.calls == 2


def test_partial_embedding_failure_discards_all_vector_scores(repo, monkeypatch):
    """后一条编码失败时，不应保留前一条的向量命中，让降级排序依赖候选顺序。"""
    from app.memory import MemoryService
    memory = MemoryService(repo)
    records = [memory.save_direct(key="custom", value=value, source_text="", trip_id=None)
               for value in ("山景", "海景")]
    cache = VectorCache(dim=8)
    vector = (1.0,) + (0.0,) * 7
    monkeypatch.setattr(cache, "embed", lambda text: vector)
    monkeypatch.setattr(cache, "get", lambda **kwargs: vector if kwargs["memory_id"] == records[0].id else None)
    result = retrieve(records, MemoryQuery(text="交通"), ranker=Ranker(vector_dim=8), vectors=cache)
    assert result.diagnostics.vector_status == "unavailable"
    assert result.diagnostics.vector_hits == 0 and result.preferences == []


