"""记忆检索金标准集评测。

用法（在 backend 目录下）：

    ..\\.venv\\Scripts\\python.exe scripts\\memory_eval.py
    ..\\.venv\\Scripts\\python.exe scripts\\memory_eval.py --json
    ..\\.venv\\Scripts\\python.exe scripts\\memory_eval.py --verbose

退出码：0 表示全部用例通过且指标达标；1 表示有回退。这个脚本与
`tests/test_memory_eval.py` 共用同一个执行器，避免"测试绿了但报告是另一套口径"。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from tests.memory_eval import CASES, THRESHOLDS, run_all  # noqa: E402


def _configure_stdout() -> None:
    """Windows 控制台默认 GBK，报告里的中文会乱码；能改就改成 UTF-8。"""
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except Exception:
        pass


def main() -> int:
    parser = argparse.ArgumentParser(description="运行记忆检索金标准集并输出指标")
    parser.add_argument("--json", action="store_true", help="输出机器可读的 JSON")
    parser.add_argument("--verbose", action="store_true", help="打印每条用例的命中明细")
    args = parser.parse_args()
    _configure_stdout()

    report = run_all()
    ok, problems = report.meets_thresholds()

    if args.json:
        payload = {
            "summary": report.summary(),
            "meets_thresholds": ok,
            "problems": problems,
            "cases": [
                {
                    "id": outcome.case_id,
                    "ok": outcome.ok,
                    "failures": outcome.failures,
                    "retrieved": outcome.retrieved,
                }
                for outcome in report.outcomes
            ],
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if ok and report.passed == len(report.outcomes) else 1

    print(f"用例数：{len(report.outcomes)}（通过 {report.passed}）")
    print(f"recall：{report.recall}（阈值 {THRESHOLDS['recall']}）")
    print(f"误注入：{report.false_injections}（阈值 {THRESHOLDS['false_injection']}）")
    print(f"澄清正确率：{report.clarification}（阈值 {THRESHOLDS['clarification']}）")

    if args.verbose:
        print("\n逐条结果：")
        for outcome in report.outcomes:
            mark = "OK  " if outcome.ok else "FAIL"
            hits = sum(len(refs) for refs in outcome.retrieved.values())
            print(f"  {mark} {outcome.case_id}  命中 {hits}")

    if problems:
        print("\n指标未达标：" + "；".join(problems))
    failures = report.failures()
    if failures:
        print("\n失败用例：")
        for outcome in failures:
            print(f"  - {outcome.case_id}")
            for reason in outcome.failures:
                print(f"      {reason}")
    return 0 if ok and not failures else 1


if __name__ == "__main__":
    raise SystemExit(main())
