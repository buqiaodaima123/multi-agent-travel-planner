"""核验 Agent：确定性规则 + 可选的语义复核。

金额、日期、重叠、预算、锁定项与修改范围由 domain.rules 计算；
LLM 只补充语义问题，不能改写规则结果，也不能把证据不足说成已核验。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.agents.base import LLMClient
from app.config import Settings
from app.domain.models import (
    BudgetBreakdown,
    DayPlan,
    Evidence,
    Severity,
    TripRequirements,
    ValidationIssue,
)
from app.domain.rules import validate_itinerary
from app.domain.policies import effective_sights_limit
from app.errors import AppError, ModelOutputError
from app.tools.base import RunContext
from app.places.planning import validate_public_places
from app.context.contracts import ContextError


class IssueOut(BaseModel):
    code: str = Field(default="other", max_length=60)
    severity: Literal["error", "warning", "info"] = "warning"
    # 核验输出是问题清单，不是散文；限长避免单条问题写成整段说明把输出预留写满。
    message: str = Field(max_length=300)
    day_index: int | None = None
    item_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    suggestion: str = Field(default="", max_length=200)


class IssuesOut(BaseModel):
    issues: list[IssueOut] = Field(default_factory=list)


def validation_evidence(req: TripRequirements, days: list[DayPlan], evidence: list[Evidence]) -> list[dict[str, Any]]:
    """提取核验必要的证据字段，保留来源与字段级估算标记，不发送整个原始工具响应。

    景点/原文证据按活动引用选择，天气按行程日期选择，路线只保留涉及本次地点的边。
    缺少字段仍然是未知：不能把投影时未传入的数据解释成“已经核验没有问题”。
    """
    referenced = {ref for day in days for item in day.items for ref in item.evidence_ids}
    names = {name for day in days for item in day.items
             for name in (item.title, item.location.name if item.location else "") if name}
    names.update(name for name in (req.hotel.name, req.hotel.location.name if req.hotel.location else "") if name)
    dates = {day.date.isoformat() for day in days}
    fields = {
        "poi": {"name", "category", "location", "ticket_price", "ticket_known", "indoor", "open_time", "close_time",
                "closed_weekdays", "reservation", "reservation_note", "suggested_minutes"},
        "weather": {"date", "condition", "temp_high", "temp_low", "wind", "note", "known"},
        "document": {"text", "document_id", "chunk_id", "char_start", "char_end", "page", "published_at", "claim"},
        "place_info": {"place_id", "visit_date", "opening", "ticket_group_minor", "ticket_breakdown",
                       "reservation_status", "reservation_deadline_passed", "visitor_results", "resolution_fingerprint"},
        "transport": {"direction", "quote_time", "price_complete", "bookable", "self_transfer", "note"},
        "hotel_quote": {"quote"},
    }
    result: list[dict[str, Any]] = []
    for ev in evidence:
        if ev.id not in referenced and ev.kind not in {"weather", "route", "place_info"}:
            continue
        if ev.kind == "weather" and str(ev.payload.get("date", ev.applicable_date)) not in dates and ev.id not in referenced:
            continue
        # 元信息让模型识别过期、失败和来源；正文只从字段白名单选择。
        entry = ev.model_dump(mode="json", include={"id", "kind", "title", "summary", "status", "fact_type", "stale",
                                                   "source_name", "source_url", "retrieved_at", "applicable_date",
                                                   "valid_until", "citation", "failure_code", "failure_message"})
        payload = {key: value for key, value in ev.payload.items() if key in fields.get(ev.kind, set())}
        if ev.kind == "place_info":
            from app.places.bridge import planning_day
            payload = planning_day(ev.payload)
        if ev.kind == "route":
            # 每条边保留自己的 fact_type，不能用整个路线工具的成功状态盖过估算边。
            matrix = ev.payload.get("matrix", {})
            matrix = matrix if isinstance(matrix, dict) else {}
            payload["matrix"] = {key: {field: value for field, value in leg.items()
                                       if field in {"minutes", "distance_km", "cost", "mode", "fact_type"}}
                                 for key, leg in matrix.items() if isinstance(leg, dict)
                                 and len(key.split("|")) == 2 and all(name in names for name in key.split("|"))}
            legs = ev.payload.get("legs", [])
            legs = legs if isinstance(legs, list) else []
            payload["legs"] = [{key: value for key, value in leg.items()
                                if key in {"from_name", "to_name", "mode", "minutes", "distance_km", "cost_estimate", "fact_type", "evidence_id", "instructions", "alternatives"}}
                               for leg in legs if isinstance(leg, dict)
                               and leg.get("from_name") in names and leg.get("to_name") in names]
            if not payload["matrix"] and not payload["legs"] and ev.id not in referenced:
                continue
        if ev.kind == "transport":
            option = ev.payload.get("option", {})
            payload["option"] = {key: value for key, value in option.items()
                                 if key in {"segments", "transfers", "total_minutes", "leave_home", "arrive_home",
                                            "leave_hotel", "arrive_hotel", "group_price", "price_complete",
                                            "price_status", "availability_status", "verification_pending",
                                            "bookable", "feasible", "rejection_reasons", "fixture"}}
        entry["payload"] = payload
        result.append(entry)
    return result


class ValidatorAgent:
    def __init__(self, settings: Settings, llm: LLMClient) -> None:
        self.settings = settings
        self.llm = llm

    def validate(
        self,
        *,
        req: TripRequirements,
        days: list[DayPlan],
        budget: BudgetBreakdown,
        evidence: list[Evidence],
        windows: dict[int, tuple[datetime, datetime]],
        base_days: list[DayPlan] | None,
        scope_day_indexes: list[int] | None,
        runtime: RunContext,
        max_sights_per_day: int | None = None,
        memory_context: dict[str, Any] | None = None,
        memory_effects: dict[str, Any] | None = None,
        current_request: str = "",
        base_version_id: str | None = None,
        travel_times: dict[str, dict] | None = None,
    ) -> list[ValidationIssue]:
        """确定性规则 → 语义复核。

        `max_sights_per_day` 来自记忆限制（节奏/行动便利），由工作流翻译后传入；
        这条规则必须在确定性层执行——提示词只是写给模型的说明，不是约束。
        `travel_times` 是本次查询的路线矩阵，用于核对接驳时长有没有凭空加料。
        """
        issues = validate_itinerary(
            req,
            days,
            budget,
            evidence,
            windows=windows,
            base_days=base_days,
            scope_day_indexes=scope_day_indexes,
            strict_scope=base_days is not None,
            max_sights_per_day=max_sights_per_day,
            travel_times=travel_times,
        )
        public_issues, current_public = [], []
        if any(item.kind == "poi" and item.payload.get("public_place_id") for item in evidence):
            if runtime is None:
                from app.errors import ConfigurationError
                raise ConfigurationError("公共景点核验必须绑定可信运行上下文")
            public_issues, current_public = validate_public_places(req, days, evidence, runtime.repo.db, trip_id=runtime.trip_id)
        issues.extend(public_issues)
        # 语义复核也使用刚解析的结果；失效的旧价格不能在报告错误后继续进入模型输入。
        evidence = [item for item in evidence if item.kind != "place_info"] + current_public
        if current_public:
            runtime.repo.save_evidence(current_public)
        # 所有来源的问题都在离开核验前补齐路由字段，返工只按结构化 owner 分派。
        from app.domain.issues import route_issues
        route_issues(issues)
        if self.settings.offline_demo or not self.llm.available:
            return issues
        projected_evidence = validation_evidence(req, days, evidence)
        try:
            result = self.llm.invoke_json(
                agent="validator",
                prompt_name="validator",
                payload={
                    "current_request": current_request,
                    "base_version_id": base_version_id,
                    "locked_items": [item.model_dump(mode="json") for day in (base_days or []) for item in day.items if item.locked],
                    "requirements": req.model_dump(mode="json"),
                    "days": [day.model_dump(mode="json") for day in days],
                    "windows": [
                        {"day_index": index, "start": start.isoformat(), "end": end.isoformat()}
                        for index, (start, end) in windows.items()
                    ],
                    "budget": budget.model_dump(mode="json"),
                    "evidence": projected_evidence,
                    "memory_context": memory_context or {},
                    "memory_effects": memory_effects or {},
                    "max_sights_per_day": effective_sights_limit(req.pace.value, max_sights_per_day),
                    "scope_day_indexes": scope_day_indexes or [],
                    # 给语义核验提供既有问题，才能去重；模型返回也不能删除这些代码结论。
                    "rule_issues": [issue.model_dump(mode="json") for issue in issues],
                },
                schema=IssuesOut,
            )
        except ContextError:
            # 预算/必保来源失败不能当作普通语义服务故障而继续给草案发通过信号。
            raise
        except (ModelOutputError, AppError) as exc:
            runtime.event(
                "validator",
                "validation",
                f"语义复核未能完成：{exc}",
                status="warning",
                payload={"error": str(exc)[:500]},
            )
            issues.append(
                ValidationIssue(
                    code="validator_llm_failed",
                    severity=Severity.WARNING,
                    message=f"语义复核未完成（{exc}），确定性规则仍已执行；不能据此宣称所有体验问题均已核验。",
                    source="agent",
                )
            )
            return issues
        existing = {(issue.code, issue.day_index, issue.item_id) for issue in issues}
        known_items = {item.id for day in days for item in day.items}
        editable_items = {item.id for day in days for item in day.items
                          if not item.locked and not item.system
                          and (not scope_day_indexes or day.day_index in scope_day_indexes)}
        editable_items -= {item.id for day in (base_days or []) for item in day.items if item.locked}
        known_evidence = {ev["id"] for ev in projected_evidence}
        for out in result.issues:
            key = (out.code, out.day_index, out.item_id)
            if key in existing:
                continue
            if out.day_index is not None and not (0 <= out.day_index < len(days)):
                continue
            # 引用必须指向真实输入，不能因为 JSON 结构正确就让编造的引用进入正式问题列表。
            item_id = out.item_id if out.item_id in known_items else None
            evidence_ids = [ref for ref in out.evidence_ids if ref in known_evidence]
            issues.append(
                ValidationIssue(
                    code=out.code,
                    severity=Severity(out.severity),
                    message=out.message,
                    day_index=out.day_index,
                    item_id=item_id,
                    evidence_ids=evidence_ids,
                    fixable=(out.severity == 'error' and item_id in editable_items
                             and out.code in {'route_unrealistic', 'pace_conflict', 'guide_claim_conflict'}),
                    suggestion=out.suggestion,
                    source="agent",
                )
            )
            existing.add(key)
        route_issues(issues)
        return issues
