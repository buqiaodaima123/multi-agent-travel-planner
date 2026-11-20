"""报价刷新与提交依赖校验；网络发生在写事务外，最终入库在写锁内复核同一快照。"""

from hashlib import sha256
import json

from app.domain.models import TransportOption, now_local
from app.domain.rules import compute_playable_windows
from app.errors import ConflictError
from app.tools.transport_contracts import ResponseContract


def digest(value):
    """对结构化依赖生成稳定指纹，不把报价正文复制到事件日志。"""
    return sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()


def business_terms(option):
    """排除查询时间和追踪 ID，保留会影响用户选择的全部班次、价格、余票和权益条件。"""
    ignored = {"id", "quote_request_id", "supplier_quote_id", "retrieved_at", "refresh_after", "supplier_valid_until"}
    terms=[{key: value for key, value in segment.model_dump(mode="json").items() if key not in ignored}
            for segment in option.segments]
    for link in (option.origin_connector,option.destination_connector):
        if link:
            terms.append({'surface':link.side,'city':link.requested_city,'via':link.via_city,'station':link.station,
                'minutes':link.leg.minutes,'cost':link.leg.cost_estimate,'point':link.point.model_dump(mode='json')})
    terms.append({'door_routes':[{'kind':s.kind,'start':s.start.isoformat(),'end':s.end.isoformat(),
        'mode':s.mode,'cost':s.cost} for s in option.door_to_door if s.kind in {'access','transfer'}]})
    return terms


def preserve_reserved_transfer_windows(original, fresh):
    """Keep a confirmed buffer only when new verified travel fits inside it.

    A faster route does not move the user's reservation. Fares, main journeys,
    surface connectors, modes and any route exceeding that buffer still require
    a new confirmation. Latest source evidence remains attached to the route.
    """
    if not (original.time_feasible and fresh.time_feasible and original.feasible and fresh.feasible):
        return False
    if business_terms(original)[:-1] != business_terms(fresh)[:-1]:
        return False
    if len(original.door_to_door) != len(fresh.door_to_door):
        return False
    changed = []
    for old, new in zip(original.door_to_door, fresh.door_to_door):
        if (old.kind, old.label, old.mode, old.cost) != (new.kind, new.label, new.mode, new.cost):
            return False
        if (old.start, old.end) == (new.start, new.end):
            continue
        if (old.kind not in {'access', 'transfer'} or old.fact_type.value != 'tool_fact'
                or new.fact_type.value != 'tool_fact' or not old.evidence_id or not new.evidence_id
                or new.start < old.start or new.end > old.end):
            return False
        changed.append((old, new))
    if not changed:
        return False
    for old, new in changed:
        minutes = new.minutes
        new.start, new.end = old.start, old.end
        new.note += f" 最新路线预计 {minutes} 分钟，沿用已确认的 {old.minutes} 分钟接驳预留时段。"
    for field in ('leave_home', 'arrive_hotel', 'leave_hotel', 'arrive_home', 'total_minutes'):
        setattr(fresh, field, getattr(original, field))
    return True


def capture_snapshot(repo, trip, days):
    """记录交通及住宿报价来源；沿用同一个确认快照，不恢复过期报价。"""
    references = {identity for day in days for item in day.items for identity in item.evidence_ids}
    sources = {}
    for identity in references:
        evidence = repo.get_evidence(identity)
        if not evidence:
            continue
        external_transport = evidence.kind == 'transport' and any(
            segment.get('quote_provider') for segment in evidence.payload.get('option', {}).get('segments', []))
        if evidence.kind == 'hotel_quote' or external_transport:
            sources[identity] = digest(evidence.model_dump(mode="json"))
    return {"requirements": digest(trip.requirements.model_dump(mode="json")),
            "accepted_version_id": trip.accepted_version_id, "sources": sources} if sources else {}


def require_snapshot(conn, trip_id, version):
    """在正式提交写锁内读取需求、基准版本和来源，防止刷新后、提交前的并发修改穿透。"""
    from app.domain.models import Evidence
    references = {identity for day in version.days for item in day.items for identity in item.evidence_ids}
    actual = {}
    for identity in references:
        row = conn.execute("SELECT payload_json FROM evidence WHERE id=? AND trip_id=?", (identity, trip_id)).fetchone()
        if not row:
            continue
        evidence = Evidence.model_validate_json(row[0])
        if evidence.kind == 'hotel_quote':
            from datetime import datetime
            from app.domain.hotel_quotes import same_quote
            expiry = evidence.valid_until
            if evidence.payload.get('source_unavailable') or not evidence.usable:
                raise ConflictError('酒店报价已失效，请重新查询', code='hotel_quote_unavailable')
            if not expiry or expiry <= datetime.now(expiry.tzinfo):
                raise ConflictError('酒店报价已过期，请重新查询', code='hotel_quote_expired')
            if not any(item.hotel_quote and identity in item.evidence_ids and
                       same_quote(evidence.payload.get('quote'), item.hotel_quote)
                       for day in version.days for item in day.items):
                raise ConflictError('酒店报价内容与待确认行程不一致', code='hotel_quote_changed')
            actual[identity] = digest(evidence.model_dump(mode='json'))
            continue
        segments = evidence.payload.get("option", {}).get("segments", [])
        if not any(segment.get("quote_provider") for segment in segments):
            continue
        if evidence.payload.get("source_unavailable"):
            raise ConflictError("交通报价已失效，请重新查询", code="transport_quote_unavailable")
        for segment in segments:
            for name in ("refresh_after", "supplier_valid_until"):
                from datetime import datetime
                value = segment.get(name)
                if value and datetime.fromisoformat(value) <= now_local():
                    raise ConflictError("交通报价需要重新检查", code="transport_quote_expired")
            if segment.get("quote_provider") and not segment.get("refresh_after"):
                raise ConflictError("交通报价缺少时效契约", code="transport_quote_expired")
        for name in ('origin_connector','destination_connector'):
            link=evidence.payload.get('option',{}).get(name)
            if link:
                from datetime import datetime
                value=link.get('refresh_after')
                if not value or datetime.fromisoformat(value)<=now_local():
                    raise ConflictError('异地枢纽接入需要重新核验',code='transport_quote_expired')
        actual[identity] = digest(evidence.model_dump(mode="json"))
    snapshot = version.transport_snapshot
    if not actual and not snapshot:
        return
    row = conn.execute("SELECT requirements_json,accepted_version_id FROM trips WHERE id=?", (trip_id,)).fetchone()
    if (not snapshot or snapshot.get("sources") != actual or not row
            or snapshot.get("requirements") != digest(json.loads(row[0]))
            or snapshot.get("accepted_version_id") != row[1]):
        raise ConflictError("交通证据、需求或正式版本已变化，请重新核验", code="transport_snapshot_changed")


def refresh_selected(settings, runtime, req, state, *, days=None, preview=False):
    """只刷新已选且到期的交通方式；变化后返回新候选，原用户确认不会自动批准新价格。"""
    from app.tools.transport_service import TransportService, can_plan_option
    from app.tools.adapters import create_transport_search_tool
    from app.domain.models import TransportQueryResult
    from app.tools.tripmatch_profiles import contract_for
    from app.domain.models import DayPlan
    from app.domain.hotel_quotes import itinerary_requirements
    req=itinerary_requirements(req,days if days is not None else [DayPlan.model_validate(d) for d in state.get('days',[])])
    from app.tools.amap import AmapClient
    amap=AmapClient(settings.amap_api_key,timeout=settings.tool_timeout_seconds) if settings.amap_configured and not settings.offline_demo else None
    service = TransportService(settings, runtime,amap=amap)
    options = {key: TransportOption.model_validate(state[key]) for key in ("outbound", "inbound") if state.get(key)}
    if days is not None:
        # 局部提案以冻结日期真正引用的方案为准，不能刷新本轮查询中的另一个便宜候选后替换原票。
        bound = {}
        for identity in {identity for day in days for item in day.items for identity in item.evidence_ids}:
            source = runtime.repo.get_evidence(identity)
            if source and source.kind == "transport" and source.payload.get("option"):
                option = TransportOption.model_validate(source.payload["option"])
                if any(segment.quote_provider for segment in option.segments):
                    key = "outbound" if option.direction == "outbound" else "inbound"
                    if key in bound and bound[key].evidence_id != option.evidence_id:
                        raise ConflictError("冻结日期引用多个不同交通方案，请明确修改范围", code="transport_locked_conflict")
                    bound[key] = option
        options.update(bound)
    evidence = {item["id"]: item for item in state.get("evidence", [])}
    changed = False
    for key, original in list(options.items()):
        external = [segment for segment in original.segments if segment.quote_provider]
        if not external:
            continue
        try:
            fingerprints = {ResponseContract.model_validate(raw).fingerprint() for raw in
                [contract_for(settings, name) for name in ("getFlightPriceByCities", "searchTrainTickets", "searchTrainTicketsByCity")]
                if raw is not None}
            if any(segment.quote_contract not in fingerprints for segment in external):
                raise ConflictError("报价解析契约已变化，请重新查询", code="transport_contract_changed")
            due = any(segment.refresh_after is None or segment.refresh_after <= now_local()
                      or (segment.supplier_valid_until and segment.supplier_valid_until <= now_local()) for segment in external)
            due = due or any(link and link.refresh_after<=now_local()
                             for link in (original.origin_connector,original.destination_connector))
            if not due:
                continue
            selected_req = req.model_copy(deep=True)
            selected_req.allowed_modes = list(dict.fromkeys(segment.mode for segment in external))
            # 显式刷新必须绕过旧报价；刷新结果也使此前的候选缓存失效。
            with runtime.repo.db.connect() as conn:
                conn.execute("DELETE FROM planning_cache WHERE trip_id=? AND cache_key LIKE 'transport-offers:%'", (runtime.trip_id,))
            call = runtime.invoke_tool("transport", create_transport_search_tool(service.provider,
                lambda: selected_req, trip_id=runtime.trip_id, refresh_segments=original.segments), {"direction": original.direction})
            if not call.ok:
                raise ConflictError(call.error_message or "交通报价刷新失败，请重新查询后确认", code=call.error_code or "transport_refresh_failed")
            found = TransportQueryResult.model_validate(call.data)
            fresh_segments = []
            for previous in original.segments:
                matches = [segment for segment in found.offers if (segment.code, segment.depart.date(), segment.from_station,
                    segment.to_station, segment.cabin) == (previous.code, previous.depart.date(), previous.from_station,
                    previous.to_station, previous.cabin)]
                if len(matches) != 1:
                    raise ConflictError("原班次/席别已不可唯一确认，请重新选择交通", code="transport_quote_unavailable")
                fresh_segments.append(matches[0])
            links=[]
            for link in (original.origin_connector,original.destination_connector):
                if link:
                    access=getattr(service.provider,'surface',None)
                    if not access or not hasattr(access,'refresh'):
                        raise ConflictError('异地枢纽接入无法刷新',code='transport_refresh_failed')
                    refreshed=access.refresh(req,link,fresh_segments)
                    if len(refreshed)!=1:
                        raise ConflictError('异地接入路线无法唯一确认',code='transport_refresh_failed')
                    links.append(refreshed[0])
            fresh = service._build_option(fresh_segments, req, original.direction,
                origin_connector=next((x for x in links if x.side=='origin'),None),
                destination_connector=next((x for x in links if x.side=='destination'),None))
            # 接驳事实不会因干线报价更新时间而丢失；刷新后的同一班次仍需按实际酒店核验。
            if service.amap is not None:
                fresh=service.refine_doors(fresh,req)
                verified=lambda option:sum(s.fact_type.value=='tool_fact' and bool(s.evidence_id)
                    for s in option.door_to_door if s.kind in {'access','transfer'})
                if fresh is None or verified(fresh)<verified(original):
                    raise ConflictError('接驳路线刷新未完成，不能退回默认估算后确认',code='transport_transfer_refresh_failed')
            elif fresh is not None and not links:
                for name in ('door_to_door','leave_home','arrive_hotel','leave_hotel','arrive_home',
                             'total_minutes','verification_pending','home_arrival_estimated','hotel_checkin_confirmed'):
                    setattr(fresh,name,getattr(original,name))
            if fresh is None or not can_plan_option(fresh, req):
                raise ConflictError("刷新后的交通不满足时间、费用或余票条件", code="transport_quote_unavailable")
            preserve_reserved_transfer_windows(original, fresh)
            different = business_terms(fresh) != business_terms(original)
            changed = changed or different
            fresh_evidence = service._option_evidence(fresh, req, original.direction)
            fresh_evidence.trip_id = runtime.trip_id
            if not different:
                # 条款未变化仅更新查询依据，沿用引用 ID；草案正文和金额保持同一业务内容。
                fresh.evidence_id = original.evidence_id
                fresh_evidence.id = original.evidence_id
                fresh_evidence.payload["option"] = fresh.model_dump(mode="json")
            else:
                old = runtime.repo.get_evidence(original.evidence_id)
                if old:
                    old.payload["source_unavailable"] = True
                    if not preview:
                        runtime.repo.save_evidence([old])
                evidence.pop(original.evidence_id, None)
            if preview:
                from app.workflow.revision_scope import revision_branch
                revision_branch().evidence[fresh_evidence.id] = fresh_evidence
            else:
                runtime.repo.save_evidence([fresh_evidence])
            evidence[fresh_evidence.id] = fresh_evidence.model_dump(mode="json")
            options[key] = fresh
        except Exception:
            old = runtime.repo.get_evidence(original.evidence_id)
            if old:
                old.payload["source_unavailable"] = True
                if not preview:
                    runtime.repo.save_evidence([old])
            raise
    return {"changed": changed, "evidence": list(evidence.values()),
            **{key: value.model_dump(mode="json") for key, value in options.items()},
            "windows": {str(index): [start.isoformat(), end.isoformat()] for index, (start, end) in
                compute_playable_windows(req, options.get("outbound"), options.get("inbound")).items()}}


def reuse_bundle(settings, runtime, req, payload, filters, report):
    """条件变化不影响交通时复用当前方案的往返班次，不再发起报价查询。

    仍然重新执行约束与时间可达性检查；任何一项不再适用就返回 None，让调用方重新查询。
    """
    from app.agents.transport import TransportBundle
    from app.domain.models import TransportPlan
    from app.tools.transport_service import TransportService, can_plan_option, transport_constraint_violations
    if not payload:
        return None
    options = {}
    for key in ("outbound", "inbound"):
        raw = payload.get(key)
        if not isinstance(raw, dict):
            return None
        try:
            option = TransportOption.model_validate(raw)
        except Exception:
            return None
        if any(segment.quote_provider for segment in option.segments) and option.search_version!='national_station_v2':
            return None
        violations = transport_constraint_violations(option, req, filters)
        if violations or not can_plan_option(option, req):
            return None
        options[key] = option
    evidence = []
    for option in options.values():
        source = runtime.repo.get_evidence(option.evidence_id) if option.evidence_id else None
        from app.context.history import evidence_expired
        if source is None or source.payload.get("source_unavailable") or evidence_expired(source):
            return None
        evidence.append(source)
    for rule, message in transport_constraint_violations(options["outbound"], req, filters):
        TransportService._report(report, rule, [segment.code for segment in options["outbound"].segments], message)
    runtime.event("transport", "reuse",
                  "条件变化不影响交通查询，复用当前方案的往返班次，只重新核验时间与约束")
    return TransportBundle(
        outbound_plan=TransportPlan(direction="outbound", options=[options["outbound"]],
                                    candidates=[options["outbound"]],
                                    recommended_id=options["outbound"].id, provider_mode="reused",
                                    note="复用当前方案交通，未重新查询报价"),
        return_plan=TransportPlan(direction="return", options=[options["inbound"]],
                                  candidates=[options["inbound"]],
                                  recommended_id=options["inbound"].id, provider_mode="reused",
                                  note="复用当前方案交通，未重新查询报价"),
        outbound=options["outbound"], inbound=options["inbound"], evidence=evidence,
        windows=compute_playable_windows(req, options["outbound"], options["inbound"]),
        selection_mode="reused",
    )


def locked_bundle(settings, runtime, req, state, base, filters, report):
    """局部修改复用正式版本真正引用的交通，不重新择优后悄悄改变冻结日期或预算。"""
    from app.agents.transport import TransportBundle
    from app.domain.models import TransportPlan
    from app.tools.transport_service import transport_constraint_violations, TransportService
    if not base or not base.transport_snapshot:
        return None
    refreshed = refresh_selected(settings, runtime, req, state, days=base.days, preview=bool(state.get("isolated_revision")))
    if refreshed["changed"]:
        raise ConflictError("冻结交通的报价已变化，请先明确重新规划交通的范围", code="transport_locked_conflict")
    plans, options, failures, evidence = {}, {}, [], []
    for key, direction in (("outbound", "outbound"), ("inbound", "return")):
        option = TransportOption.model_validate(refreshed[key])
        violations = transport_constraint_violations(option, req, filters)
        for rule, message in violations:
            TransportService._report(report, rule, [segment.code for segment in option.segments], message)
            failures.append({"direction": direction, "code": "transport_locked_constraint_conflict", "message": message})
        plans[key] = TransportPlan(direction=direction, provider_mode="locked", fixture=False,
            options=[] if violations else [option], rejected=[option] if violations else [],
            recommended_id=None if violations else option.id, note="局部修改复用正式行程中的交通，仅重新核验来源与限制")
        options[key] = None if violations else option
        source = runtime.repo.get_evidence(option.evidence_id)
        if source:
            evidence.append(source)
    return TransportBundle(outbound_plan=plans["outbound"], return_plan=plans["inbound"],
        outbound=options["outbound"], inbound=options["inbound"], evidence=evidence, failures=failures,
        windows=compute_playable_windows(req, options["outbound"], options["inbound"]), selection_mode="locked")
