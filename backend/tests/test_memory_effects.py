"""阶段 3.4 回归：记忆限制要真正改变交通与规划，而不是只出现在提示词里。

三个断言层次：
1. 解释器（`interpret_effects`）：能映射的映射，不能映射的显式标记 unapplied；
2. 交通工具（`TransportService`）：筛选真的排除了候选，并留下"排除了哪些班次"；
3. 端到端（工作流）：用户能看到"这条记忆改了什么"，删除后下一轮不再生效。
"""

from __future__ import annotations

from datetime import datetime, timedelta

from app.config import Settings
from app.domain.models import (
    BudgetBreakdown,
    TransportFilters,
    TransportOffer,
    TripRequirements,
)
from app.domain.policies import check_pace_capacity
from app.domain.rules import validate_itinerary
from app.memory.contracts import (
    MemoryConditions,
    MemoryHit,
    MemoryResult,
    MemorySource,
)
from app.memory.effects import interpret_effects
from app.memory.manager import MemoryService
from app.storage.db import Database, Repository
from app.tools.base import RunContext
from app.tools.transport_service import TransportService
from tests.helpers import FULL_REQ, at, d, make_poi_evidence, sight, simple_day


def _hit(key: str, value: str, *, strength: str = "constraint") -> MemoryHit:
    return MemoryHit(
        memory_id=f"mem_{key}",
        version=1,
        key=key,
        value=value,
        strength=strength,  # type: ignore[arg-type]
        subject="self",
        scope="global",
        scope_value="",
        conditions=MemoryConditions(),
        source=MemorySource(kind="user_direct", text="用户明确保存"),
    )


def _result(*hits: MemoryHit, conflicts: list | None = None) -> MemoryResult:
    return MemoryResult(task="transport", constraints=list(hits), conflicts=conflicts or [])


def _req(**overrides) -> TripRequirements:
    data = dict(FULL_REQ)
    data.update(overrides)
    return TripRequirements.model_validate(data)


# ---------------------------------------------------------------- 解释器


def test_transport_constraints_become_structured_filters():
    """交通类限制翻译成筛选条件，并保留"是哪条记忆、执行了什么"。"""
    effects = interpret_effects(
        _result(_hit("transport", "不坐夜班航班"), _hit("transport", "只坐火车")), _req()
    )
    assert effects.filters.avoid_night is True
    assert effects.filters.allowed_modes == ["train"]
    rules = {effect.rule for effect in effects.applied}
    assert {"avoid_night", "allowed_modes"} <= rules
    assert all(effect.target == "transport" for effect in effects.applied)


def test_transfer_and_pace_constraints_are_translated():
    """直达/少换乘 → 换乘上限；节奏/少走路 → 每日景点上限。"""
    direct = interpret_effects(_result(_hit("transport", "必须直达")), _req())
    assert direct.filters.max_transfers == 0

    fewer = interpret_effects(_result(_hit("transport", "少换乘")), _req())
    assert fewer.filters.max_transfers == 1

    relaxed = interpret_effects(_result(_hit("pace", "轻松节奏")), _req())
    assert relaxed.max_sights_per_day == 2
    assert any(effect.rule == "pace_cap" for effect in relaxed.applied)

    walking = interpret_effects(_result(_hit("mobility", "少走路，避免楼梯")), _req())
    assert walking.max_sights_per_day == 2
    assert any(effect.target == "planner" for effect in walking.applied)
    assert any(effect.target == "unapplied" and "楼梯" in effect.reason for effect in walking.applied)


def test_unmapped_constraints_are_reported_not_faked():
    """无法确定性执行的属性必须标 unapplied，不能假装生效。"""
    effects = interpret_effects(_result(_hit("hotel_area", "西湖附近")), _req())
    assert effects.filters == TransportFilters()
    assert effects.max_sights_per_day is None
    assert [effect.target for effect in effects.applied] == ["unapplied"]
    assert "没有确定性执行器" in effects.applied[0].reason


def test_conflicting_constraint_is_held_back_until_clarified():
    """同一属性存在待澄清分歧时不执行，避免猜错用户意图。"""
    effects = interpret_effects(
        _result(_hit("transport", "只坐高铁")), _req(), conflicting_keys={"transport"}
    )
    assert effects.filters.allowed_modes is None
    assert effects.applied[0].target == "unapplied"
    assert "分歧" in effects.applied[0].reason


def test_explicit_pace_choice_cannot_be_relaxed_by_long_term_constraint():
    """本次明确节奏优先于长期限制：限制只能在用户本次选择之上收紧。"""
    req = _req(pace="intensive", preference_overrides={"pace": "intensive"})
    effects = interpret_effects(_result(_hit("pace", "轻松节奏")), req)
    assert effects.max_sights_per_day == 2  # 限制更紧，取更小值


# ---------------------------------------------------------------- 交通工具


def _offer(code: str, mode: str, depart_hour: int, arrive_hour: int, *, price: float = 800) -> TransportOffer:
    day = at(0)
    return TransportOffer(
        direction="outbound",
        mode=mode,
        carrier="测试承运人",
        code=code,
        from_city="哈尔滨",
        from_station="哈尔滨站",
        to_city="杭州",
        to_station="杭州站",
        depart=day + timedelta(hours=depart_hour),
        arrive=day + timedelta(hours=arrive_hour),
        price_per_person=price,
        seats_available=9,
    )


class _StubProvider:
    """固定返回给定班次，用来验证"限制是否真的进入筛选"而不是依赖 fixture 时刻表。"""

    mode = "fixture"
    fixture = True

    def __init__(self, offers: list[TransportOffer]) -> None:
        self.offers = offers

    def search(self, direction: str, req: TripRequirements) -> list[TransportOffer]:
        return [offer.model_copy(deep=True) for offer in self.offers]


def _transport_service(tmp_path) -> TransportService:
    from app.domain.models import Trip
    settings = Settings(_env_file=None, offline_demo=True, data_dir=tmp_path)
    repo = Repository(Database(settings.resolve_database_path()))
    repo.create_trip(Trip(id="trip_effect"))
    repo.create_run("run_effect", "trip_effect", "offline", settings.prompt_version)
    runtime = RunContext(repo, "trip_effect", "run_effect", mode="offline")
    return TransportService(settings, runtime)


def test_night_filter_removes_offers_and_reports_codes(tmp_path):
    """夜班筛选：夜间班次被排除，报告里给出具体班次号。"""
    service = _transport_service(tmp_path)
    service.provider = _StubProvider(
        [
            _offer("MU0001", "flight", 2, 5),   # 凌晨起飞 -> 夜班
            _offer("MU0002", "flight", 9, 12),  # 正常
            _offer("G0003", "train", 8, 20),
        ]
    )
    report: list[dict] = []
    plan, _ = service.search(_req(), "outbound", filters=TransportFilters(avoid_night=True), report=report)
    codes = {segment.code for option in plan.options for segment in option.segments}
    assert "MU0001" not in codes
    assert {"MU0002", "G0003"} <= codes
    night_reports = [item for item in report if item["rule"] == "avoid_night"]
    assert night_reports and night_reports[0]["codes"] == ["MU0001"]


def test_transfer_cap_marks_options_rejected_with_reason(tmp_path):
    """换乘上限：超限方案进入 rejected 并写明原因，不是凭空消失。"""
    service = _transport_service(tmp_path)
    service.provider = _StubProvider(
        [
            # 经上海的两段行程 = 1 次换乘，限制为 0 时应被拒
            TransportOffer(
                direction="outbound", mode="flight", code="MU1001", from_city="哈尔滨",
                from_station="哈尔滨机场", to_city="上海", to_station="上海机场",
                depart=at(0, 7, 0), arrive=at(0, 10, 0),
                price_per_person=700, seats_available=9,
            ),
            TransportOffer(
                direction="outbound", mode="train", code="G1002", from_city="上海",
                from_station="上海站", to_city="杭州", to_station="杭州站",
                depart=at(0, 13, 0), arrive=at(0, 14, 0),
                price_per_person=73, seats_available=20,
            ),
        ]
    )
    report: list[dict] = []
    plan, _ = service.search(
        _req(), "outbound", filters=TransportFilters(max_transfers=0), report=report
    )
    assert plan.options == []
    assert plan.rejected
    # 使用时间可行的衔接，单独验证用户的直达限制确实排除该方案。
    assert any("记忆限制：换乘" in reason for reason in plan.rejected[0].rejection_reasons)
    assert any(item["rule"] == "max_transfers" for item in report)


# ---------------------------------------------------------------- 规划执行


def test_pace_capacity_rule_flags_overflow_for_llm_output():
    """LLM 路径过去只靠提示词限制景点数；现在由代码检查并给出可返工的问题。"""
    req = _req()
    evidence = make_poi_evidence()
    start = at(0, 9, 0)
    items = [
        sight(f"景点{index}", start + timedelta(hours=index * 2), start + timedelta(hours=index * 2 + 1), evidence.id)
        for index in range(3)
    ]
    day = simple_day(0, req.start_date, start, at(0, 20, 0), items)
    budget = BudgetBreakdown()

    overflow = validate_itinerary(req, [day], budget, [evidence], max_sights_per_day=2)
    assert [issue.code for issue in overflow].count("pace_capacity_exceeded") == 1
    assert all(issue.fixable for issue in overflow if issue.code == "pace_capacity_exceeded")

    allowed = validate_itinerary(req, [day], budget, [evidence], max_sights_per_day=3)
    assert not [issue for issue in allowed if issue.code == "pace_capacity_exceeded"]

    direct = check_pace_capacity([day], limit=2)
    assert len(direct) == 1 and "超过当前节奏上限 2 个" in direct[0].message


# ---------------------------------------------------------------- 端到端


def test_train_only_memory_changes_transport_and_is_explained(service):
    """端到端：记忆"只坐火车"→ 推荐班次全为铁路，且工作区视图能说明影响点。

    演示班次的 G1202 06:30 发车需要 06:00 出门，因此把最早出发时间放宽到 05:30；
    否则限制会让去程无解，那是"限制与需求冲突"的另一种正确行为。
    """
    service.memory.save_direct(
        key="transport", value="只坐火车", strength="constraint",
        source_text="用户明确保存", trip_id=None,
    )
    from tests.helpers import planned_trip

    requirements = dict(FULL_REQ)
    requirements["earliest_departure"] = d(0) + "T05:30"
    requirements["latest_return"] = d(2) + "T22:30"
    accepted = planned_trip(service, requirements)
    trip_id = accepted["trip"]["id"]
    state = service.workflow.get_state(trip_id)
    assert state["outbound"]["segments"][0]["mode"] == "train"
    assert state["inbound"]["segments"][0]["mode"] == "train"

    effects = service.view(trip_id)["memory_effects"]
    rules = {effect["rule"] for effect in effects}
    assert "allowed_modes" in rules
    assert all(effect["target"] == "transport" for effect in effects if effect["rule"] == "allowed_modes")
    # 影响点要能说出"排除了哪些班次"，而不是只说"已应用"。
    applied = next(effect for effect in effects if effect["rule"] == "allowed_modes")
    assert applied["removed"] and any(code.startswith("MU") for code in applied["removed"])


def test_impossible_constraint_fails_with_explanation_not_silent_downgrade(service):
    """限制与时间窗冲突时显式失败，并说明"是按限制筛完才没有方案"。"""
    service.memory.save_direct(
        key="transport", value="只坐火车", strength="constraint",
        source_text="用户明确保存", trip_id=None,
    )
    requirements = {**FULL_REQ, "earliest_departure": d(0) + "T07:00"}
    created = service.create_trip(message="", requirements=requirements)
    trip_id = created["trip"]["id"]
    result = service.respond(trip_id, "confirm", {})
    pending = result["pending_action"]
    assert pending["type"] == "constraint_conflict"
    assert "限制" in pending["message"] or "方案" in pending["message"]
    effects = service.view(trip_id)["memory_effects"]
    assert any(effect["rule"] == "allowed_modes" for effect in effects)


def test_deleted_constraint_stops_affecting_next_run(service):
    """删除后下一轮检索不再产生该限制（工作流每个节点都重读，不复用快照）。"""
    from app.memory.context import build_query

    memory = MemoryService(service.repo)
    record = service.memory.save_direct(
        key="transport", value="不坐夜班航班", strength="constraint",
        source_text="用户明确保存", trip_id=None,
    )
    req = service.repo.get_trip(service.create_trip(message="", requirements=FULL_REQ)["trip"]["id"]).requirements
    before = interpret_effects(memory.search(build_query(req, trip_id="trip_x", task="transport")), req)
    assert before.filters.avoid_night is True

    assert service.memory.delete(record.id, expected_version=record.version)
    after = interpret_effects(memory.search(build_query(req, trip_id="trip_x", task="transport")), req)
    assert after.filters.avoid_night is False
    assert after.applied == []
