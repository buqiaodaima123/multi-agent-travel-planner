"""记忆检索评测执行器（阶段 3.3）。

同一个执行器同时服务于 pytest 与命令行脚本，保证"测试里过的"和"报告里看的"
是同一套指标，不存在两套口径。

指标定义：

* **recall**：所有用例的期望命中（四个通路合起来）中，实际命中的比例；
* **false_injection**：可用/候选通路中所有非期望命中及 forbid 命中（按记录去重，零容忍）；
* **clarification**：该问的时候问了、不该问的时候没问的比例；
* **determinism**：同一用例连续两次检索结果完全一致。
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from unittest import mock

from app.config import Settings
from app.domain.models import MemoryConditions, Trip
from app.memory.contracts import MemoryContext, MemoryQuery, MemoryResult
from app.memory.manager import MemoryService
from app.storage.db import Database, Repository
from tests.memory_goldens import CASES

CHANNELS = ("preferences", "constraints", "needs_context", "overridden")

# 阈值是"回归护栏"而不是目标：当前实现高于它，出现回退时测试会失败。
THRESHOLDS = {
    "recall": 0.95,
    "false_injection": 0,
    "clarification": 0.90,
}


@dataclass
class CaseOutcome:
    case_id: str
    failures: list[str] = field(default_factory=list)
    retrieved: dict[str, list[str]] = field(default_factory=dict)
    expected: set[tuple[str, str]] = field(default_factory=set)
    missed: set[tuple[str, str]] = field(default_factory=set)
    false_injections: list[str] = field(default_factory=list)
    questions: int = 0
    expected_questions: bool = False
    deterministic: bool = True

    @property
    def ok(self) -> bool:
        return not self.failures


@dataclass
class Report:
    outcomes: list[CaseOutcome]

    @property
    def recall(self) -> float:
        expected = sum(len(outcome.expected) for outcome in self.outcomes)
        if not expected:
            return 1.0
        missed = sum(len(outcome.missed) for outcome in self.outcomes)
        return round(1 - missed / expected, 4)

    @property
    def false_injections(self) -> int:
        return sum(len(outcome.false_injections) for outcome in self.outcomes)

    @property
    def clarification(self) -> float:
        if not self.outcomes:
            return 1.0
        correct = sum(
            1 for outcome in self.outcomes
            if bool(outcome.questions) == outcome.expected_questions
        )
        return round(correct / len(self.outcomes), 4)

    @property
    def passed(self) -> int:
        return sum(1 for outcome in self.outcomes if outcome.ok)

    def failures(self) -> list[CaseOutcome]:
        return [outcome for outcome in self.outcomes if not outcome.ok]

    def meets_thresholds(self) -> tuple[bool, list[str]]:
        """聚合指标与逐例业务断言共同作为门禁，异常或多返回记录均不能被平均值掩盖。"""
        problems: list[str] = []
        if not self.outcomes:
            problems.append("评测集为空")
        failed = self.failures()
        if failed:
            problems.append(f"存在 {len(failed)} 条未通过的金标准用例")
        if self.recall < THRESHOLDS["recall"]:
            problems.append(f"recall {self.recall} < {THRESHOLDS['recall']}")
        if self.false_injections > THRESHOLDS["false_injection"]:
            problems.append(
                f"误注入 {self.false_injections} > {THRESHOLDS['false_injection']}"
            )
        if self.clarification < THRESHOLDS["clarification"]:
            problems.append(
                f"澄清正确率 {self.clarification} < {THRESHOLDS['clarification']}"
            )
        return not problems, problems

    def summary(self) -> dict[str, object]:
        return {
            "cases": len(self.outcomes),
            "passed": self.passed,
            "recall": self.recall,
            "false_injection": self.false_injections,
            "clarification": self.clarification,
            "thresholds": THRESHOLDS,
        }


def _service(root: Path) -> MemoryService:
    """每个用例独立数据库：用例之间不能互相看到记忆，也不能共享向量缓存。"""
    settings = Settings(_env_file=None, offline_demo=True, data_dir=root)
    repo = Repository(Database(settings.resolve_database_path()))
    return MemoryService(repo)


def _resolve(value: Any, trips: dict[str, str]) -> Any:
    """支持用例里的 `@name` 引用：trip 的真实 id 在运行时生成，用例不能写死。"""
    if isinstance(value, str) and value.startswith("@"):
        name = value[1:]
        if name not in trips:
            raise AssertionError(f"用例引用了未声明的旅行：{name}")
        return trips[name]
    return value


def _save(memory: MemoryService, item: dict, trips: dict[str, str], created_at=None) -> str:
    """按用例描述写入记忆；返回值用于把随机 id 映射回稳定 ref。"""
    common = {
        "key": item["key"],
        "value": item["value"],
        "source_text": "用户明确保存",
        "trip_id": None,
        "subject": item.get("subject", "self"),
        "scope": item.get("scope", "global"),
        "scope_value": _resolve(item.get("scope_value", ""), trips),
        "conditions": MemoryConditions(**(item.get("conditions") or {})),
        "strength": item.get("strength", "preference"),
        "expires_at": item.get("expires_at"),
    }
    if created_at is None:
        return memory.save_direct(**common).id
    # 过期场景必须先在有效期内创建，再推进检索时钟；不依赖评测机器日期。
    with mock.patch('app.memory.types.semantic.now_local', return_value=created_at):
        record = memory.save_direct(**common)
    record.created_at = record.updated_at = record.confirmed_at = created_at
    # 记录已由 save_direct 写入；这里只需要回填历史时间戳，不能再走 add_memory（唯一键冲突）。
    with memory.repo.db.connect() as conn:
        conn.execute(
            "UPDATE memories SET created_at=?, updated_at=?, confirmed_at=? WHERE id=?",
            (created_at.isoformat(), created_at.isoformat(), created_at.isoformat(), record.id),
        )
    return record.id


def _build_case(case: dict, root: Path) -> tuple[MemoryService, dict[str, str], dict[str, str]]:
    memory = _service(root)
    trips: dict[str, str] = {}
    for name in case.get("trips", []):
        trips[name] = memory.repo.create_trip(Trip()).id
    mapping: dict[str, str] = {}
    for item in case.get("memories", []):
        mapping[item["ref"]] = _save(memory, item, trips, case.get('created_at'))
    for item in case.get("proposals", []):
        record = memory.propose(
            key=item["key"], value=item["value"], source_text="", trip_id=None,
            subject=item.get("subject", "self"), scope=item.get("scope", "global"),
            scope_value=_resolve(item.get("scope_value", ""), trips),
            conditions=MemoryConditions(**(item.get("conditions") or {})),
            strength=item.get("strength", "preference"),
        )
        if item.get("reject"):
            memory.reject(record.id)
        mapping[item["ref"]] = record.id
    return memory, mapping, trips


def _query(case: dict, trips: dict[str, str]) -> MemoryQuery:
    context = case.get("context") or {}
    return MemoryQuery(
        task=case.get("task", "lookup"),
        text=case.get("text", ""),
        context=MemoryContext(
            trip_id=_resolve(context.get("trip_id"), trips),
            destination_city=context.get("destination_city", ""),
            conditions=MemoryConditions(party=context.get("party"), purpose=context.get("purpose")),
            overrides=case.get("overrides") or {},
        ),
        keys=case.get("keys") or [],
        top_k=case.get("top_k", 6),
        max_constraints=case.get("max_constraints", 12),
    )


def _run(memory: MemoryService, query: MemoryQuery, now: datetime | None) -> MemoryResult:
    if now is None:
        return memory.search(query)
    # 只替换检索层的"现在"：用例用固定的过期边界验证生命周期，不依赖机器时间。
    with mock.patch("app.memory.retrieval.now_local", return_value=now):
        return memory.search(query)


def run_case(case: dict, root: Path) -> CaseOutcome:
    memory, mapping, trips = _build_case(case, root)
    reverse = {memory_id: ref for ref, memory_id in mapping.items()}
    query = _query(case, trips)
    result = _run(memory, query, case.get("now"))
    again = _run(memory, query, case.get("now"))

    outcome = CaseOutcome(case_id=case["id"], expected_questions=bool(case.get("expect", {}).get("questions")))
    for channel in CHANNELS:
        outcome.retrieved[channel] = [
            reverse.get(hit.memory_id, hit.memory_id) for hit in getattr(result, channel)
        ]
    outcome.questions = len(result.questions)
    outcome.deterministic = result.model_dump() == again.model_dump()

    expect = case.get("expect", {})
    for channel in CHANNELS:
        if channel == "constraints" and "constraint_count" in expect:
            # 数量型断言已经覆盖该通道；截断保留哪几条由稳定排序决定，不能按 ref 断言。
            continue
        if channel == "preferences" and "preference_count" in expect:
            continue
        expected = set(expect.get(channel, []))
        actual = set(outcome.retrieved[channel])
        # 期望按“通路+记录”统计，不能把 constraints 错放 preferences 也算召回成功。
        outcome.expected |= {(channel, ref) for ref in expected}
        outcome.missed |= {(channel, ref) for ref in expected - actual}
        if expected - actual:
            outcome.failures.append(f"{channel} 缺少 {sorted(expected - actual)}（实际 {sorted(actual)}）")
        if actual - expected:
            outcome.failures.append(f"{channel} 多出 {sorted(actual - expected)}")
            if channel in {"preferences", "constraints", "needs_context"}:
                for ref in sorted(actual - expected):
                    if ref not in outcome.false_injections:
                        outcome.false_injections.append(ref)

    forbidden = set(case.get("forbid", []))
    # forbid 的语义是"不能作为本次可用输入"；出现在 overridden 里恰恰是正确行为
    # （本次明确要求优先、长期偏好本轮不生效），所以不把 overridden 计入误注入。
    for channel in ("preferences", "constraints", "needs_context"):
        leaked = forbidden & set(outcome.retrieved[channel])
        for ref in sorted(leaked):
            if ref not in outcome.false_injections:
                outcome.false_injections.append(ref)
                outcome.failures.append(f"{channel} 误注入 {ref}")

    wants_questions = bool(expect.get("questions"))
    if outcome.questions and not wants_questions:
        outcome.failures.append(f"不应澄清却提出 {outcome.questions} 个问题")
    if wants_questions and not outcome.questions:
        outcome.failures.append("需要澄清但没有提出问题")

    if "constraint_count" in expect and len(result.constraints) != expect["constraint_count"]:
        outcome.failures.append(
            f"限制数量应为 {expect['constraint_count']}，实际 {len(result.constraints)}"
        )
    if "preference_count" in expect and len(result.preferences) != expect["preference_count"]:
        outcome.failures.append(
            f"偏好数量应为 {expect['preference_count']}，实际 {len(result.preferences)}"
        )
    if "omitted_constraints" in expect and result.constraints_omitted != expect["omitted_constraints"]:
        outcome.failures.append(
            f"限制省略数应为 {expect['omitted_constraints']}，实际 {result.constraints_omitted}"
        )
    if "omitted_preferences" in expect and result.omitted_preferences != expect["omitted_preferences"]:
        outcome.failures.append(
            f"偏好省略数应为 {expect['omitted_preferences']}，实际 {result.omitted_preferences}"
        )
    if expect.get("keyword_reason"):
        reasons = [reason for hit in result.preferences for reason in hit.reasons]
        if not any("BM25" in reason for reason in reasons):
            outcome.failures.append("命中理由里没有 BM25 证据")

    if not outcome.deterministic:
        outcome.failures.append("同一查询两次结果不一致")
    return outcome


def run_all(root: Path | None = None) -> Report:
    """跑完整金标准集；每个用例一个独立临时数据库。"""
    outcomes: list[CaseOutcome] = []
    with tempfile.TemporaryDirectory(prefix="memory-eval-") as temp:
        base = Path(temp) if root is None else root
        for case in CASES:
            case_root = base / case["id"]
            case_root.mkdir(parents=True, exist_ok=True)
            try:
                outcomes.append(run_case(case, case_root))
            except Exception as exc:  # 用例本身异常也要计入报告，而不是中断整轮评测
                outcome = CaseOutcome(case_id=case["id"])
                outcome.failures.append(f"执行异常：{type(exc).__name__}: {exc}")
                outcomes.append(outcome)
    return Report(outcomes=outcomes)
