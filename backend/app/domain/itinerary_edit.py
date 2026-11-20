"""直接编辑复用现有预算、核验、版本与导出路径。"""
from app.domain.models import (DayPlan, ItineraryItem, ItemType, FactType, ItineraryVersion,
                               ChangeProposal, ProposalStatus, VersionStatus, TransportOption)
from app.domain.rules import build_budget, validate_itinerary, diff_days, has_errors
from app.errors import ConflictError, InputError
from app.tools.transport_freshness import capture_snapshot
from datetime import timedelta


def local_transfer(item):
    return (item.type == ItemType.TRANSFER and not item.locked and
            (bool(item.route_key) or (not item.system and item.location and item.location.has_coordinates
             and ("市内" in item.cost_note or item.title.startswith(("打车前往","步行前往","公交/地铁前往","打车备选前往"))))))


def refresh_local_transfers(req,day,routes):
    from app.tools.transport_service import estimate_leg
    items=[i for i in day.items if not local_transfer(i)]
    origin=req.hotel.location
    cursor=day.window_start
    added=[]
    destinations=sorted(items,key=lambda i:i.start)
    activities=[i for i in destinations if i.type in {ItemType.SIGHT,ItemType.MEAL,ItemType.REST}]
    if activities and origin and origin.has_coordinates:
        # 返回住宿点也计入交通；保留最后一个活动后的剩余时间。
        destinations.append(ItineraryItem(type=ItemType.REST,title="返回住宿",start=day.window_end,
            end=day.window_end+timedelta(minutes=1),location=origin))
    for item in destinations:
        if item.type not in {ItemType.SIGHT,ItemType.MEAL,ItemType.REST}:continue
        point=item.location
        if point and point.has_coordinates and origin and origin.has_coordinates and point!=origin:
            leg=routes.get(f"{origin.name}|{point.name}")
            estimate=estimate_leg(origin,point)
            minutes=int(leg.get("minutes",estimate.minutes)) if leg else estimate.minutes
            start=item.start-timedelta(minutes=minutes)
            if start<cursor:
                raise InputError(f"前往“{item.title}”至少需要预留{minutes}分钟接驳，请调整开始时间")
            mode = leg.get("mode") if leg else "taxi"
            label = {"walk":"步行", "transit":"公交/地铁", "taxi":"打车备选"}.get(mode,"市内接驳")
            added.append(ItineraryItem(type=ItemType.TRANSFER,title=f"{label}前往{point.name}",start=start,end=item.start,
                location=point,cost=float(leg.get("cost") or 0) if leg else float(estimate.cost_estimate or 0),
                cost_note="市内接驳：沿用已查路线" if leg and leg.get("queried_for") else "编辑后市内接驳估算，公交地铁线路待查询，非可下单报价",
                notes="；".join(leg.get("instructions",[])) if leg else "新增路段的公共交通待查询，可通过对话重新规划",
                evidence_ids=[leg["evidence_id"]] if leg and leg.get("evidence_id") else [],
                fact_type=FactType(leg.get("fact_type","model_estimate")) if leg else FactType.MODEL_ESTIMATE))
        if point and point.has_coordinates:origin=point
        cursor=item.end
    day.items=sorted(items+added,key=lambda i:i.start)


def edit_day(service, trip_id, body):
    if service.is_planning(trip_id):
        raise ConflictError('正在规划，可以在对话中保存调整要求；本次完成后再编辑安排。')
    workflow, repo = service.workflow, service.repo
    with workflow._lock:
        trip = repo.require_trip(trip_id)
        view = service.view(trip_id)
        pending = (view.get("pending_action") or {}).get("type")
        if pending not in {None, "plan_confirmation", "proposal_confirmation"}:
            raise ConflictError("请先处理当前旅行条件，再编辑行程")
        proposal = repo.get_proposal(view["proposal"]["id"]) if view["proposal"] else None
        accepted = repo.get_accepted_version(trip_id)
        raw = view["draft"] or view["accepted_version"]
        if not raw:
            raise ConflictError("请先生成行程")
        current = ItineraryVersion.model_validate(raw)
        if body.target_id != (proposal.id if proposal else current.id):
            raise ConflictError("行程已更新，请重新打开编辑")
        days = proposal.to_full_itinerary(accepted) if proposal else current.days
        days = [day.model_copy(deep=True) for day in days]
        day = next((d for d in days if d.day_index == body.day_index), None)
        if day is None:
            raise InputError("行程没有这个日期")
        original = {i.id: i for i in day.items}
        state = workflow.get_state(trip_id)
        evidence = repo.list_evidence(trip_id)
        pois = {p["evidence_id"]: p for p in state.get("pois", []) if p.get("evidence_id")}
        items, ids = [], set()
        for data in body.items:
            if data.end <= data.start:
                raise InputError("结束时间必须晚于开始时间")
            if data.id:
                if data.id not in original or data.id in ids:
                    raise InputError("条目不属于当前日期或重复")
                item = original[data.id].model_copy(deep=True)
            else:
                poi = pois.get(data.poi_evidence_id)
                if not poi:
                    raise InputError("新增景点请从本次查询的候选中选择")
                item = ItineraryItem(type=ItemType.SIGHT, title=poi["name"], start=data.start, end=data.end,
                    location=poi.get("location"), evidence_ids=[data.poi_evidence_id],
                    fact_type=FactType(poi.get("fact_type", "unverified")),
                    cost=float(poi.get("ticket_price") or 0) * trip.requirements.group_size,
                    cost_note="按全组人数计算门票" if poi.get("ticket_price") is not None else "票价未核验，未计入总价")
            item.start, item.end = data.start, data.end
            if data.title is not None and data.title != item.title:
                if item.type == ItemType.SIGHT:
                    raise InputError("更换景点请先删除，再选择新的景点候选")
                item.title = data.title
            if data.cost is not None and data.cost != item.cost:
                item.cost, item.cost_note = data.cost, "用户手动填写的全组费用"
            item = ItineraryItem.model_validate(item.model_dump())
            if data.id and (original[data.id].locked or original[data.id].type not in {ItemType.SIGHT, ItemType.MEAL, ItemType.REST}):
                if item != original[data.id]:
                    raise ConflictError("交通、酒店与已锁定安排不能在这里修改，请通过对话调整")
            items.append(item); ids.add(item.id)
        for item in original.values():
            if (item.locked or item.type not in {ItemType.SIGHT, ItemType.MEAL, ItemType.REST}) and not local_transfer(item) and item.id not in ids:
                raise ConflictError("不能删除交通、酒店或已锁定安排")
        day.items = sorted(items, key=lambda i: i.start)
        from app.domain.hotel_quotes import itinerary_requirements
        route_req = itinerary_requirements(trip.requirements, days)
        refresh_local_transfers(route_req,day,state.get("routes") or {})
        sights=[i.title for i in day.items if i.type==ItemType.SIGHT]
        day.title=f"第 {day.day_index+1} 天："+("、".join(sights) or "自由安排")
        outbound = TransportOption.model_validate(state["outbound"]) if state.get("outbound") else None
        inbound = TransportOption.model_validate(state["inbound"]) if state.get("inbound") else None
        missing=[] if route_req.hotel.location and route_req.hotel.location.has_coordinates else ["住宿位置尚未确定，编辑后的住宿接驳费用待核实"]
        budget = build_budget(trip.requirements, days, outbound, inbound,extra_incomplete=missing)
        issues = validate_itinerary(trip.requirements, days, budget, evidence,
            windows={d.day_index:(d.window_start,d.window_end) for d in days},
            # 手动编辑是用户明确挑选：允许同一景点被再次安排（例如想再去一次），
            # 但仍检查时间重叠、游玩窗口、锁定项与预算这些硬约束。
            enforce_content_quality=False)
        if has_errors(issues):
            raise InputError("；".join(i.message for i in issues if i.severity.value == "error"),
                             details=[i.model_dump(mode="json") for i in issues])
        summary = "手动编辑：已更新第" + str(body.day_index + 1) + "天，费用与时间已重新核算"
        values = {"days":[d.model_dump(mode="json") for d in days], "budget":budget.model_dump(mode="json"),
                  "issues":[i.model_dump(mode="json") for i in issues], "summary":summary,
                  "needs_repair":False,"unresolved":False,"error":None,"transport_refresh_required":False}
        if accepted:
            scope = sorted(set((proposal.scope_day_indexes if proposal else []) + [body.day_index]))
            updated = ChangeProposal(trip_id=trip_id,base_version_id=accepted.id,base_version_number=accepted.version_number,
                scope_day_indexes=scope,days=[d for d in days if d.day_index in scope],budget=budget,issues=issues,
                diff=diff_days(accepted.days,days,scope),summary=summary,instruction=summary,generation_mode="manual")
            updated.transport_snapshot = capture_snapshot(repo,trip,days)
            repo.save_proposal(updated)
            if proposal:
                proposal.status=ProposalStatus.CANCELLED;repo.save_proposal(proposal)
            values.update(proposal_id=updated.id,base_version_id=accepted.id,scope=scope,mode="revision",draft_edit=False)
            node = "proposal_builder"
        else:
            updated = ItineraryVersion(trip_id=trip_id,version_number=repo.next_version_number(trip_id),
                days=days,budget=budget,issues=issues,summary=summary,generation_mode="manual")
            updated.transport_snapshot=capture_snapshot(repo,trip,days)
            repo.save_version(updated);repo.set_version_status(current.id,VersionStatus.REJECTED)
            values.update(draft_version_id=updated.id,mode="initial",draft_edit=False)
            node = "validator"
        config=workflow._config(trip_id)
        workflow.graph.update_state(config,values,as_node=node)
        workflow.graph.invoke(None,config)
        workflow.history.append(trip_id,kind="user_itinerary_edit",role="user",content={"day_index":body.day_index})
        workflow.history.append(trip_id,kind="itinerary_update",role="assistant",content={"summary":summary})
        return service.view(trip_id)
