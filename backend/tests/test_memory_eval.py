"""阶段 3.3：金标准集回归。

指标门槛写在 `tests/memory_eval.py::THRESHOLDS`：recall ≥ 0.95、误注入 = 0、
澄清正确率 ≥ 0.90。任何"优化"都必须先过这里，再谈体验。
"""

from __future__ import annotations

from tests.memory_eval import CASES, THRESHOLDS, run_all


def test_golden_dataset_is_large_enough_and_unique():
    """数据集本身要有约束：太少没有统计意义，重复 id 会让报告无法定位。"""
    assert len(CASES) >= 30
    ids = [case["id"] for case in CASES]
    assert len(ids) == len(set(ids))
    # 每条用例至少要断言一个通路或明确禁止某种召回，否则它只是在"跑通"。
    for case in CASES:
        expect = case.get("expect") or {}
        assert expect or case.get("forbid"), f"{case['id']} 没有任何断言"


def test_memory_goldens_meet_thresholds():
    report = run_all()
    ok, problems = report.meets_thresholds()
    detail = [f"{outcome.case_id}: {outcome.failures}" for outcome in report.failures()]
    assert ok, problems + detail
    assert report.passed == len(report.outcomes), detail
    # 误注入单独断言：即使比例达标，只要有一条例外就不通过。
    assert report.false_injections == 0, detail
    # 确定性：同一用例两次检索必须逐字段一致。
    assert all(outcome.deterministic for outcome in report.outcomes), detail


def test_thresholds_are_not_silently_relaxed():
    """防止有人为了让测试过而把门槛调低；调门槛必须是一次显式的、有说明的修改。"""
    assert THRESHOLDS == {"recall": 0.95, "false_injection": 0, "clarification": 0.90}
