"""Java 业务服务与 Python Agent 服务之间的内部任务契约。

里程碑 1 只做一件事：让 Java 能用真实身份提交一次规划并拿回现有五个 Agent 的
结果。因此这里是一层薄适配——任务登记、身份校验、状态查询，真正的规划仍然由
现有的 TripService 执行，工作流代码不改。

已知边界（里程碑 3 才处理，写在这里避免误读）：
- 任务登记表在进程内，重启后丢失；正式方案不依赖它，丢失只影响进度查询。
- 任务与旅行一一对应；同一旅行并发提交会被现有 Service 的 condition_lock 串行化。
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field

from app.auth import current_actor
from app.errors import AppError, ConflictError, NotFoundError

router = APIRouter(prefix="/internal", tags=["internal"])

TERMINAL_STATUSES = frozenset({"succeeded", "failed", "cancelled", "needs_input"})


class AgentRunCreate(BaseModel):
    """Java 提交的规划任务。run_id 由 Java 生成，两侧共用同一个标识。"""

    run_id: str = Field(min_length=8, max_length=64, alias="runId")
    message: str = Field(default="", max_length=4000)
    trip_id: str | None = Field(default=None, alias="tripId")
    title: str | None = Field(default=None, max_length=200)
    requirements: dict[str, Any] | None = None

    model_config = {"populate_by_name": True}


@dataclass
class AgentRun:
    run_id: str
    actor_id: str
    message: str
    trip_id: str | None = None
    title: str | None = None
    requirements: dict[str, Any] | None = None
    status: str = "queued"
    phase: str = "creating_trip"
    error: str | None = None
    cancelled: bool = False
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    worker_done: bool = False


class AgentRunRegistry:
    """进程内任务登记表。提交只排队，规划在独立线程执行，HTTP 立即返回。"""

    def __init__(self, service: Any) -> None:
        self.service = service
        self._runs: dict[str, AgentRun] = {}
        self._lock = threading.RLock()
        self._executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="internal-run")

    # ── 提交 ────────────────────────────────────────────────────────────────
    def submit(self, payload: AgentRunCreate, actor_id: str) -> dict[str, Any]:
        with self._lock:
            existing = self._runs.get(payload.run_id)
            if existing is not None:
                if existing.actor_id != actor_id:
                    raise ConflictError("同一运行编号已被其他身份使用")
                return self.snapshot(payload.run_id)  # 幂等：重复提交返回同一任务
            run = AgentRun(run_id=payload.run_id, actor_id=actor_id, message=payload.message,
                           trip_id=payload.trip_id, title=payload.title, requirements=payload.requirements)
            if payload.trip_id:
                # 复用的旅行必须先通过所有者检查，避免借 Java 身份读取他人行程。
                self.service.repo.require_trip(payload.trip_id)
                run.phase = "planning"
            self._runs[run.run_id] = run
        # 请求线程的上下文里有已验证 Actor；带进工作线程，工作流写库时才归属正确用户。
        self._executor.submit(copy_context().run, self._execute, run)
        return self.snapshot(run.run_id)

    def _execute(self, run: AgentRun) -> None:
        run.started_at = time.time()
        run.status = "running"
        try:
            if run.trip_id is None:
                # create_trip 会直接跑一次现有工作流：条件齐备时它已经产出方案，
                # 缺条件时它会停下来提问。两种情况都不该再调一次 begin_plan，
                # 否则同一个旅行会被重复规划。
                view = self.service.create_trip(
                    message=run.message, requirements=run.requirements or {}, title=run.title)
                run.trip_id = view["trip"]["id"]
                run.phase = "planning"
                if _has_output(view) or _needs_input(view):
                    return
            if run.cancelled:
                return
            # 只有继续规划已存在的旅行时，才显式推进现有工作流。
            self.service.begin_plan(run.trip_id)
        except Exception as exc:  # 任务失败要能查到原因，不能吞掉
            run.status = "failed"
            run.error = f"{type(exc).__name__}: {exc}"
            run.finished_at = time.time()
        finally:
            run.worker_done = True

    # ── 查询 ────────────────────────────────────────────────────────────────
    def require(self, run_id: str) -> AgentRun:
        with self._lock:
            run = self._runs.get(run_id)
        if run is None:
            raise NotFoundError("运行不存在")
        if run.actor_id != current_actor().user_id:
            raise NotFoundError("运行不存在")  # 不向其他身份暴露运行存在性
        return run

    def snapshot(self, run_id: str) -> dict[str, Any]:
        run = self.require(run_id)
        if run.status not in TERMINAL_STATUSES:
            self._refresh(run)
        return self._render(run)

    def _refresh(self, run: AgentRun) -> None:
        """状态以现有 Service 的真实执行态为准，登记表只记归属和失败原因。"""
        if run.error:
            run.status, run.finished_at = "failed", run.finished_at or time.time()
            return
        if run.trip_id and self.service.is_planning(run.trip_id):
            run.status = "running"
            return
        if run.trip_id is None:
            run.status = "queued" if run.started_at is None else "running"
            return
        try:
            view = self.service.view(run.trip_id)
        except AppError as exc:
            run.status, run.error, run.finished_at = "failed", str(exc), time.time()
            return
        execution_error = (view.get("execution") or {}).get("error")
        if execution_error:
            run.status, run.error, run.finished_at = "failed", str(execution_error), time.time()
            return
        if _has_output(view):
            run.status, run.finished_at = "succeeded", time.time()
            return
        if _needs_input(view):
            run.status, run.finished_at = "needs_input", time.time()
            return
        if run.worker_done:
            # 线程结束了却没有方案也没有提问：明确记为失败，不能一直显示"运行中"。
            run.status = "failed"
            run.error = run.error or "规划结束但没有产出方案"
            run.finished_at = run.finished_at or time.time()
            return
        run.status = "running" if run.started_at else "queued"

    def _render(self, run: AgentRun) -> dict[str, Any]:
        progress: dict[str, Any] = {"phase": run.phase, "running": run.status == "running"}
        result = None
        if run.trip_id:
            try:
                view = self.service.view(run.trip_id)
            except AppError:
                view = {}
            pending = view.get("pending_action") or {}
            version = view.get("draft") or view.get("accepted_version")
            data = pending.get("data") or {}
            progress.update({
                "pendingType": pending.get("type"),
                "questions": data.get("questions") or [],
                "hasDraft": bool(version),
                # 核验未通过时把原因带给调用方，Java 页面才能解释"为什么没有方案"。
                "issues": [{key: issue.get(key) for key in ("code", "severity", "message", "suggestion")}
                           for issue in (data.get("issues") or [])[:10]],
            })
            if run.status == "succeeded" and version:
                result = {
                    "tripId": run.trip_id,
                    "title": (view.get("trip") or {}).get("title"),
                    "versionId": version.get("id"),
                    "versionNumber": version.get("version_number"),
                    "days": len(version.get("days") or []),
                    "totalCost": (version.get("budget") or {}).get("total"),
                }
        return {
            "runId": run.run_id,
            "actorId": run.actor_id,
            "tripId": run.trip_id,
            "status": run.status,
            "phase": run.phase,
            "error": run.error,
            "createdAt": _iso(run.created_at),
            "startedAt": _iso(run.started_at),
            "finishedAt": _iso(run.finished_at),
            "progress": progress,
            "result": result,
        }

    def cancel(self, run_id: str) -> dict[str, Any]:
        run = self.require(run_id)
        with self._lock:
            if run.status in TERMINAL_STATUSES:
                return self._render(run)
            run.cancelled = True
            run.status = "cancelled"
            run.finished_at = time.time()
        if run.trip_id:
            try:
                self.service.cancel_pending(run.trip_id)
            except AppError:
                # 没有可取消的等待动作时，取消任务本身仍然成立；结果不会再被采纳。
                pass
        return self._render(run)


def _has_output(view: dict[str, Any]) -> bool:
    """已经有了可看的方案（草案或正式版本），任务即视为完成。"""
    return bool(view.get("draft") or view.get("accepted_version") or view.get("proposal"))


def _needs_input(view: dict[str, Any]) -> bool:
    """等待用户决定的任务不算失败。

    两种挂起动作都属于"人还没决定"：clarification 是条件不足需要补充；
    unresolved_issues 是核验未通过（例如超预算），需要用户调整条件或明确接受。
    """
    pending = view.get("pending_action") or {}
    if pending.get("type") in {"clarification", "unresolved_issues"}:
        return True
    return bool(((view.get("condition_updates") or {}).get("questions")))


def _iso(value: float | None) -> str | None:
    if value is None:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _registry(request: Request) -> AgentRunRegistry:
    return request.app.state.agent_runs


@router.post("/agent-runs", status_code=202)
def create_agent_run(request: Request, body: AgentRunCreate) -> dict[str, Any]:
    """受理一次规划任务。身份来自签名请求头，不来自正文。"""
    return _registry(request).submit(body, current_actor().user_id)


@router.get("/agent-runs/{run_id}")
def get_agent_run(request: Request, run_id: str) -> dict[str, Any]:
    return _registry(request).snapshot(run_id)


@router.post("/agent-runs/{run_id}/cancel")
def cancel_agent_run(request: Request, run_id: str) -> dict[str, Any]:
    return _registry(request).cancel(run_id)
