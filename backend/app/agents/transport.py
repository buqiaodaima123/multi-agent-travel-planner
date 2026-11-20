"""交通 Agent：查询往返候选、组合、筛选并给出已查询范围内的推荐。

组合范围来自 `TransportPlan.candidates`（计算池），不是展示给用户的 8 个候选。
时间可行、票价已知/完整、余票可售、满足预算分别判断，任一失败都给不同原因。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.config import Settings
from app.domain.models import (
    Evidence,
    TransportFilters,
    TransportOption,
    TransportPlan,
    TripRequirements,
    new_id,
)
from app.domain.rules import compute_playable_windows
from app.tools.base import RunContext
from app.tools.transport_service import TransportService, can_plan_option, planning_blocker


@dataclass
class TransportBundle:
    outbound_plan: TransportPlan
    return_plan: TransportPlan
    outbound: TransportOption | None = None
    inbound: TransportOption | None = None
    evidence: list[Evidence] = field(default_factory=list)
    windows: dict[int, tuple[datetime, datetime]] = field(default_factory=dict)
    failures: list[dict[str, str]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    selection_mode: str = "auto_recommended"
    # 本次实际生效的筛选条件与"排除了哪些候选"：用于回答"记忆如何影响交通"。
    filters: dict = field(default_factory=dict)
    filter_report: list[dict] = field(default_factory=list)
    # 预算只做比较，不因为预算不足清空仍然可行的时间方案。
    budget_status: dict = field(default_factory=dict)
    audit: dict = field(default_factory=dict)
    # 门到门缺证据项（跨城末段、家庭地址未知等），需要补查或让用户确认。
    pending_checks: list[dict] = field(default_factory=list)
    retry_codes: list[str] = field(default_factory=list)

    @property
    def complete(self) -> bool:
        return self.outbound is not None and self.inbound is not None


PRICE_CODES = {"price_unavailable"}
TIME_CODES = {"time_infeasible", "earliest_departure", "latest_return", "arrive_after_end",
              "hotel_checkin_day", "arrive_midnight", "early_hotel_departure", "connection_too_short",
              "purchased_conflict"}
AVAILABILITY_CODES = {"sold_out"}
CONSTRAINT_CODES = {"allowed_modes", "avoid_night", "max_transfers", "transfers_limit"}


def search_failure_codes(plan: TransportPlan) -> set[str]:
    return {code for failure in plan.failures for code in failure.get("detail_codes", []) if code}


def dominant_reason(codes: set[str]) -> str:
    """把多层过滤结果归成一个用户能理解的类别；价格不足与时间不可行不能混为一谈。"""
    if codes & PRICE_CODES:
        return "transport_price_unavailable"
    if codes & AVAILABILITY_CODES:
        return "transport_sold_out"
    if codes & CONSTRAINT_CODES:
        return "transport_constraint_conflict"
    if codes & TIME_CODES:
        return "transport_time_infeasible"
    return "transport_no_option"


def failure_presentation(bundle):
    """查询没完成不能解释成用户时间冲突，也不要求用户放宽条件。"""
    if any(f.get('code')=='mcp_supplier_insufficient_balance' for f in bundle.failures):
        return {'type':'transport_service_unavailable','title':'交通服务账户余额不足',
                'message':'交通供应商账户余额不足，暂时无法查询或刷新报价。已有资料已保留；无需因此修改旅行日期、预算或城市。',
                'failures':bundle.failures,'suggestions':[]}
    selection_codes = {"no_selected_outbound", "no_selected_return", "no_feasible_option",
                       "no_destination_stay_window", "budget_insufficient_transport",
                       "transport_time_infeasible", "transport_price_unavailable", "transport_sold_out",
                       "transport_constraint_conflict", "transport_no_option",
                       "purchased_ticket_constraint_conflict", "aviation_location_ambiguous",
                       "aviation_location_not_found",'location_ambiguous'}
    missing_plans = [plan for plan, selected in ((bundle.outbound_plan, bundle.outbound),
                                                 (bundle.return_plan, bundle.inbound)) if selected is None]
    # 任何不属于“筛选后没有方案”的失败都说明查询本身没完成，不能归因到用户条件。
    query_failed = any(f.get("code") not in selection_codes for plan in missing_plans for f in plan.failures)
    failures = [f for f in bundle.failures
                if not query_failed or f.get("code") not in selection_codes]
    message = "；".join(dict.fromkeys(f.get("message", "") for f in failures if f.get("message")))
    terrestrial=any(any(s.mode=='train' for o in [*p.pool,*p.rejected] for s in o.segments) or
        any(row.get('kind')=='location_catalog' and row.get('status')=='ok' for row in p.coverage)
        for p in (bundle.outbound_plan,bundle.return_plan))
    questions = list(dict.fromkeys(f["message"] for f in failures
                     if f.get("code") in {"aviation_location_ambiguous", "aviation_location_not_found",'location_ambiguous'}
                     and f.get("message") and not (terrestrial and f.get('code')=='aviation_location_not_found')))
    if questions:
        return {"type": "clarification", "title": "请明确交通地点", "message": message,
                "questions": questions, "failures": failures, "suggestions": []}
    if query_failed:
        return {"type": "transport_query_failed", "title": "交通查询未完成",
                "message": (message or "交通服务查询尚未完成")
                           + "。尚不能判断是否有符合条件的班次，无需因此修改日期、预算或目的地。",
                "failures": failures, "suggestions": ["重新查询交通"]}
    codes = {f.get("code") for f in failures}
    if codes & {"transport_price_unavailable"}:
        return {"type": "transport_price_unavailable", "title": "缺少可用票价",
                "message": (message or "查询到班次，但没有可用的成人票面价，无法比较费用或计入预算")
                           + "。这不是时间不可行，系统不会把未知价格按 0 元计入。",
                "failures": failures,
                "suggestions": ["稍后重新查询报价", "允许按估算规划（费用标记为未知）"]}
    if codes & {"transport_sold_out"}:
        return {"type": "transport_sold_out", "title": "余票不足",
                "message": (message or "查询到的班次余票不足或已售罄") + "。可以换日期、换班次或增加可接受的交通方式。",
                "failures": failures, "suggestions": ["更换出发/返程日期", "允许其他交通方式"]}
    if codes & {"no_destination_stay_window"}:
        return {"type": "no_destination_stay_window", "title": "目的地停留时间不足",
                "message": (message or "往返班次组合没有可用的目的地停留时间")
                           + "。系统不会自动放宽日期或返程截止时间，请调整时间条件。",
                "failures": failures, "suggestions": ["提前去程或推迟返程", "更换班次", "延长旅行天数"]}
    if bundle.pending_checks:
        return {"type": "transport_transfer_unverified", "title": "末段接驳待确认",
                "message": (message or "返程停在其他城市，尚缺返回出发城市的路线依据")
                           + "。已保留已有班次，需要补查返回目标城市的交通。",
                "failures": failures, "suggestions": ["补查返回出发城市的交通", "选择终到出发城市的班次"]}
    return {"type": "constraint_conflict", "title": "交通约束冲突",
            "message": (message or "在已查询的班次中没有满足时间条件的往返组合")
                       + "。系统不会自动放宽日期、预算或更换目的地，请用户决定。",
            "failures": failures,
            "suggestions": ["放宽最早班次出发/最晚返回（到站／落地）时间", "增加预算或允许更多换乘", "更换出发地/目的地"]}


class TransportAgent:
    def __init__(self, settings: Settings, runtime: RunContext, amap=None) -> None:
        self.settings = settings
        self.runtime = runtime
        self.service = TransportService(settings, runtime, amap=amap)

    def plan(
        self,
        req: TripRequirements,
        *,
        filters: TransportFilters | None = None,
        report: list[dict] | None = None,
    ) -> TransportBundle:
        """查询往返并组合方案；`filters` 来自已确认的长期限制，`report` 收集排除记录。"""
        collected: list[dict] = report if report is not None else []
        outbound_plan, out_evidence = self.service.search(
            req, "outbound", filters=filters, report=collected
        )
        return_plan, ret_evidence = self.service.search(
            req, "return", filters=filters, report=collected
        )
        bundle = TransportBundle(
            outbound_plan=outbound_plan,
            return_plan=return_plan,
            evidence=out_evidence + ret_evidence,
            filters=filters.model_dump(mode="json") if filters is not None else {},
            filter_report=collected,
            audit={"outbound": outbound_plan.audit, "return": return_plan.audit},
        )
        bundle.failures.extend(outbound_plan.failures)
        bundle.failures.extend(return_plan.failures)
        outbound = outbound_plan.recommended
        inbound = return_plan.recommended
        limit = req.budget_limit_group()

        def stay_ok(out: TransportOption, ret: TransportOption) -> bool:
            # 没有到达/离店时刻时无法判断停留窗口，交给后续核验标注，而不是先判死。
            return not (out.arrive_hotel and ret.leave_hotel) or out.arrive_hotel < ret.leave_hotel

        pool_out = [option for option in outbound_plan.pool if can_plan_option(option, req)]
        pool_ret = [option for option in return_plan.pool if can_plan_option(option, req)]
        pairs = [(out, ret) for out in pool_out for ret in pool_ret if stay_ok(out, ret)]
        if limit is not None and outbound and inbound:
            status = self._budget_status(req, outbound, inbound)
        else:
            status = {}
        base_valid = (outbound is not None and inbound is not None
                      and can_plan_option(outbound, req) and can_plan_option(inbound, req)
                      and stay_ok(outbound, inbound))
        if pairs and not base_valid:
            outbound, inbound = self._best_pair(pairs, req, limit)
        if pairs and outbound and inbound and limit is not None:
            reserve = self._reserve(req, outbound, inbound)
            if reserve["known_total"] > limit:
                cheapest = self._best_pair(pairs, req, limit, prefer_budget=True)
                if cheapest is not None:
                    outbound, inbound = cheapest
            outbound_plan.recommended_id, return_plan.recommended_id = outbound.id, inbound.id
            status = self._budget_status(req, outbound, inbound)
        elif outbound and inbound:
            outbound_plan.recommended_id, return_plan.recommended_id = outbound.id, inbound.id
        if pairs and outbound and inbound and status:
            if status["unknown"]:
                bundle.warnings.append(
                    "往返交通含未知费用，未按 0 元计入；总价与预算是否满足仍待交通/住宿报价确认。")
            if status["over_budget"]:
                bundle.warnings.append(
                    f"往返交通与住宿等基本预留合计约 ¥{status['known_total']:.0f}，"
                    f"已超过预算上限 ¥{status['limit']:.0f}；系统保留时间可行的班次，不宣称满足预算。")
                bundle.failures.append({
                    "direction": "both", "code": "budget_insufficient_transport",
                    "message": (f"时间可行但费用超出预算：已知合计约 ¥{status['known_total']:.0f}"
                                f"（上限 ¥{status['limit']:.0f}）" +
                                ("，且含未知费用" if status["unknown"] else "")),
                })
        elif not pairs and not bundle.failures:
            codes = search_failure_codes(outbound_plan) | search_failure_codes(return_plan)
            reason = dominant_reason(codes)
            if pool_out and pool_ret:
                # 两侧都能规划，但没有任何往返组合有停留时间。
                reason = "no_destination_stay_window"
                bundle.failures.append({
                    "code": reason,
                    "message": "往返班次组合没有可用的目的地停留时间：去程到达晚于或等于返程离店时间，"
                               "与价格是否完整无关。",
                })
            else:
                bundle.failures.append({
                    "code": reason,
                    "message": self._reason_message(reason, outbound_plan, return_plan),
                })
        if outbound and inbound:
            # 选定后再补查末段接驳：只用已选两程，不逐个候选调用地图服务。
            refined_out, refined_in = self._refine_pair(req, outbound, inbound, pool_out, pool_ret, stay_ok)
            if refined_out is not outbound or refined_in is not inbound:
                outbound, inbound = refined_out, refined_in
                self._replace_option(outbound_plan, outbound)
                self._replace_option(return_plan, inbound)
                self._refresh_evidence(bundle, req, outbound, inbound)
                if outbound is not None:
                    outbound_plan.recommended_id = outbound.id
                if inbound is not None:
                    return_plan.recommended_id = inbound.id
                if outbound is None or inbound is None:
                    codes = search_failure_codes(outbound_plan) | search_failure_codes(return_plan)
                    bundle.failures.append({
                        "code": dominant_reason(codes or {"time_infeasible"}),
                        "message": "补查末段接驳后，原候选不再满足最晚返回（到站／落地）或到达时间；"
                                   "系统未按市内固定耗时放行，请调整时间条件或补充接驳信息。",
                    })
        if outbound is None:
            bundle.failures.append(
                {"direction": "outbound", "code": "no_selected_outbound", "message": "去程没有满足时间条件的可选方案"}
            )
        else:
            bundle.outbound = outbound
            if outbound.rejection_reasons:
                bundle.warnings.extend(f"去程：{reason}" for reason in outbound.rejection_reasons)
        if inbound is None:
            bundle.failures.append(
                {"direction": "return", "code": "no_selected_return", "message": "返程没有满足时间条件的可选方案"}
            )
        else:
            bundle.inbound = inbound
            if inbound.rejection_reasons:
                bundle.warnings.extend(f"返程：{reason}" for reason in inbound.rejection_reasons)
        if outbound and inbound and limit is not None:
            status=self._budget_status(req,outbound,inbound)
            bundle.failures=[f for f in bundle.failures if f.get('code')!='budget_insufficient_transport']
            if status['over_budget']:
                bundle.failures.append({'direction':'both','code':'budget_insufficient_transport',
                    'message':f"含已查接驳的基础费用预留约 ¥{status['known_total']:.0f}，预算上限 ¥{status['limit']:.0f}；不代表全网不存在其他方案"})
        bundle.budget_status = status
        if outbound and inbound:
            for option in (outbound, inbound):
                for pending in option.verification_pending:
                    if pending.get("severity") == "error":
                        bundle.pending_checks.append({"direction": option.direction, **pending})
            price_states = {outbound.price_status, inbound.price_status}
            if price_states == {"complete"}:
                pass
            elif "unknown" in price_states:
                bundle.warnings.append("交通缺少成人票面价，费用未计入总价，不能据此保证预算充足。")
            else:
                bundle.warnings.append(
                    "交通只有票面价，税费/附加费用尚未确认；已知费用为下限估算，不代表最终总价。")
            if any(not option.bookable for option in (outbound, inbound)):
                bundle.warnings.append("所选班次的余票/可售状态尚未完整核实，不代表可按此价购买。")
            if outbound.has_gap("intercity_home_transfer_unverified") or inbound.has_gap(
                    "intercity_home_transfer_unverified"):
                bundle.warnings.append(
                    "返程末段到达非出发城市站点，缺回到出发城市的路线依据；未按市内接驳时间推算到家时间。")
            bundle.windows = compute_playable_windows(req, outbound, inbound)
            bundle.selection_mode = (
                "purchased"
                if outbound_plan.provider_mode == "purchased" and return_plan.provider_mode == "purchased"
                else "auto_recommended"
            )
        if self.runtime is not None:
            for direction, plan in (("outbound", outbound_plan), ("return", return_plan)):
                self.runtime.event(
                    "transport", "candidate_layers",
                    f"{direction}：原始记录 {plan.audit.get('records', 0)}，"
                    f"可规划 {plan.audit.get('eligible', 0)}，计算池 {plan.audit.get('calculation_pool', 0)}，"
                    f"展示 {plan.audit.get('displayed', 0)}",
                    status="ok" if plan.options else "warning",
                    payload={"audit": plan.audit},
                )
        return bundle

    def _refine_pair(self, req: TripRequirements, outbound: TransportOption, inbound: TransportOption,
                     pool_out: list[TransportOption], pool_ret: list[TransportOption], stay_ok) -> tuple:
        """补查末段接驳后核对时间；不满足时有限次尝试其他候选，而不是照旧放行。"""
        def refine_choices(pool,selected,left,right):
            if any(s.fact_type.value=='user_document' for s in selected.segments):
                candidates=[selected]
            else:
                stem=lambda name:name.strip().removesuffix('市')
                def priority(option):
                    # 名称只影响有限查询顺序；真正的衔接与费用仍查询地图后比较。
                    matches=int(option.segments[0].from_station.startswith(stem(left)))+int(option.segments[-1].to_station.startswith(stem(right)))
                    from app.tools.transport_service import station_change_count
                    return (-matches,station_change_count(option),len(option.segments),
                            option.group_price if option.group_price is not None else 1e12,option.total_minutes)
                candidates=[selected,*sorted(pool,key=priority)]
            results=[];seen=set()
            cap=4
            for option in candidates:
                identity=tuple((s.mode,s.code,s.from_station,s.to_station,s.depart) for s in option.segments)
                if identity in seen:continue  # 不在同一失效换乘的不同席别之间来回循环。
                seen.add(identity)
                refined=self.service.refine_doors(option,req)
                if can_plan_option(refined,req):results.append(refined)
                if len(seen)>=cap:break
            return results
        outs=refine_choices(pool_out,outbound,req.origin_city,req.destination_city)
        returns=refine_choices(pool_ret,inbound,req.destination_city,req.origin_city)
        if not outs or not returns:
            return (outs[0] if outs else None,returns[0] if returns else None)
        pairs=[(a,b) for a in outs for b in returns if stay_ok(a,b)]
        if not pairs:return None,None
        return self._best_pair(pairs,req,req.budget_limit_group(),prefer_budget=True)

    @staticmethod
    def _replace_option(plan: TransportPlan, option: TransportOption | None) -> None:
        if option is None:
            return
        plan.options = [option if item.id == option.id else item for item in plan.options]
        if not any(item.id==option.id for item in plan.options):
            plan.options=[option,*plan.options][:max(1,len(plan.options))]
        plan.candidates = [option if item.id == option.id else item for item in plan.candidates]

    def _refresh_evidence(self, bundle: TransportBundle, req: TripRequirements,
                          outbound: TransportOption | None, inbound: TransportOption | None) -> None:
        """补查后的选项必须有自己的证据；旧证据不能再描述新时间。"""
        replaced = {item.id for item in (outbound, inbound) if item is not None}
        kept = [evidence for evidence in bundle.evidence
                if not (evidence.kind == "transport"
                        and evidence.payload.get("option", {}).get("id") in replaced)]
        for option in (outbound, inbound):
            if option is None:
                continue
            evidence = self.service._option_evidence(option, req, option.direction)
            option.evidence_id = evidence.id
            kept.append(evidence)
            known = {ev.id for ev in kept}
            for step in option.door_to_door:
                if step.evidence_id and step.evidence_id not in known:
                    route = self.runtime.repo.get_evidence(step.evidence_id)
                    if route:
                        kept.append(route)
                        known.add(route.id)
        bundle.evidence = kept

    @staticmethod
    def _reserve(req: TripRequirements, outbound: TransportOption, inbound: TransportOption) -> dict:
        from app.domain.costing import planning_cost_guidance
        guidance = planning_cost_guidance(req, outbound, inbound)
        return {"known_total": float(guidance["base_cost_reserve"]),
                "unknown": any(option.group_price is None or not option.price_complete or
                    any('费用未知' in step.note or '费用未计入' in step.note for step in option.door_to_door)
                    for option in (outbound, inbound)),
                "unknown_accommodation": guidance["accommodation"]["amount"] is None}

    def _budget_status(self, req: TripRequirements, outbound: TransportOption, inbound: TransportOption) -> dict:
        limit = req.budget_limit_group()
        reserve = self._reserve(req, outbound, inbound)
        if limit is None:
            return {}
        return {"limit": float(limit), "known_total": reserve["known_total"],
                "unknown": reserve["unknown"], "unknown_accommodation": reserve["unknown_accommodation"],
                # 未知费用不能算作满足预算；只有全部已知且不超限才认为通过比较。
                "over_budget": reserve["known_total"] > limit,
                "within_budget": None if (reserve["unknown"] or reserve["unknown_accommodation"])
                else reserve["known_total"] <= limit}

    def _best_pair(self, pairs, req: TripRequirements, limit: float | None, *, prefer_budget: bool = False):
        def score(pair):
            from app.domain.costing import planning_cost_guidance
            out, ret = pair
            reserve = float(planning_cost_guidance(req, out, ret)["base_cost_reserve"])
            unknown = sum(1 for item in pair if item.group_price is None)
            over = max(0.0, reserve - limit) if limit is not None else 0.0
            if prefer_budget:
                return (unknown, over, reserve, sum(item.total_minutes for item in pair))
            # 先保证可规划（没有未知费用），再比较预算与耗时。
            return (unknown, over, sum(item.total_minutes for item in pair), reserve)

        return min(pairs, key=score)

    @staticmethod
    def _reason_message(reason: str, outbound_plan: TransportPlan, return_plan: TransportPlan) -> str:
        reasons = []
        for label, plan in (("去程", outbound_plan), ("返程", return_plan)):
            detail = "；".join(item.get("message", "") for item in plan.rejected[:2] if item.rejection_reasons)
            reasons.append(f"{label}：{detail or '没有可规划候选'}")
        return {
            "transport_price_unavailable": "价格信息不足，无法比较费用：" + "；".join(reasons),
            "transport_time_infeasible": "时间条件不满足：" + "；".join(reasons),
            "transport_sold_out": "余票不足或已售罄：" + "；".join(reasons),
            "transport_constraint_conflict": "与交通方式/换乘限制冲突：" + "；".join(reasons),
        }.get(reason, "没有可用的交通方案：" + "；".join(reasons))
