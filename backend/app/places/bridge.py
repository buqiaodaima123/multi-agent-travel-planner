"""D3 工作流适配：以外部 ID 连接候选 POI 与公共事实，按天生成可重查的全组证据。"""

from datetime import timedelta
from hashlib import sha256

from app.auth import current_actor
from app.domain.models import Evidence, EvidenceStatus, FactType
from app.places.query import PlaceInfoService


def resolve_poi_days(req, poi, service, actor, query=None):
    """每次规划重新读取发布链，清理检查点中的旧结果，不按同名景点自动套用规则。"""
    poi.public_days = {}
    place_id = service.find_provider(actor, poi.provider, poi.id, poi.adcode) if poi.provider and poi.id else None
    poi.public_place_id = place_id
    if not place_id or not req.start_date:
        return []
    # 已绑定结构化来源时不能降级回旧的静态时间/票价，尤其不能用它掩盖冲突或过期。
    poi.ticket_price, poi.open_time, poi.close_time, poi.closed_weekdays, poi.reservation = None, "", "", [], "unknown"
    for index in range(req.days):
        day = req.start_date + timedelta(days=index)
        poi.public_days[day.isoformat()] = query(place_id, day) if query else service.group_info(actor, place_id, day, req.travelers)
    return list(poi.public_days.values())


def place_evidence(trip_id, poi, data):
    """证据 ID 隔离旅行并绑定解析指纹；同一来源因日期/人数不同不能共用费用结果。"""
    key = sha256((trip_id + data["resolution_fingerprint"]).encode()).hexdigest()[:24]
    return Evidence(id="ev_place_" + key, trip_id=trip_id, kind="place_info", title=poi.name,
        summary=f"{data['visit_date']}：开放={data['opening']['status']}，全组门票={'已知' if data['ticket_group_minor'] is not None else '待核实'}",
        status=EvidenceStatus.OK, fact_type=FactType(data["fact_type"]), source_name="公共景点已审核事实",
        applicable_date=data["visit_date"], payload=data,
        citation="；".join(dict.fromkeys(f"{reference['source']['document_id']} v{reference['source']['version']} 字符{reference['source']['char_start']}-{reference['source']['char_end']}"
            for info in data["visitor_results"] for reference in info["facts"])))


def enrich_research(req, runtime, result):
    """Research 与规划共用接线，保存当天证据 ID；事件只记数量、状态，正文不复制进日志。"""
    if runtime is None:
        # 纯提示词契约调用可以没有数据库；带公共身份/旧快照时必须校验，不能跳过检查。
        if any(poi.public_place_id or (poi.provider and poi.id) for poi in result.pois) or any(item.kind == "place_info" for item in result.evidence):
            from app.errors import ConfigurationError
            raise ConfigurationError("公共景点解析必须绑定可信运行上下文")
        return
    service, actor = PlaceInfoService(runtime.repo.db), current_actor()
    from app.tools.places import create_place_info_tool
    bound = create_place_info_tool(service, actor, trip_id=runtime.trip_id, requirements=lambda: req, group=True)
    def query(place_id, day):
        """实际经过 @tool 边界并记录调用；失败不产生成功的日期证据或空结果冒充成功。"""
        call = runtime.invoke_tool("research", bound,
            {"place_id": place_id, "visit_date": day.isoformat()}, fact_type=FactType.PUBLIC_FACT)
        if not call.ok:
            from app.errors import AppError
            raise AppError("公共景点信息查询失败", code=call.error_code or "place_info_failed", status_code=502)
        return call.data
    result.evidence = [item for item in result.evidence if item.kind != "place_info"]
    count = 0
    for poi in result.pois:
        for data in resolve_poi_days(req, poi, service, actor, query=query):
            evidence = place_evidence(runtime.trip_id, poi, data)
            data["evidence_id"] = evidence.id
            result.evidence.append(evidence)
            count += 1
        # 原 POI 证据补充稳定的身份连接，日期/价格仍使用独立的 place_info 证据。
        for evidence in result.evidence:
            if evidence.id == poi.evidence_id:
                evidence.payload["public_place_id"] = poi.public_place_id
                evidence.payload["provider"] = poi.provider
                evidence.payload["id"] = poi.id
                evidence.payload["adcode"] = poi.adcode
                if poi.public_place_id:
                    evidence.payload.update(ticket_price=None, open_time="", close_time="", closed_weekdays=[], reservation="unknown")
    if count:
        runtime.event("research", "place_info", f"解析 {count} 项按日期和人数适用的景点信息",
                      payload={"date_queries": count, "source": "reviewed_public_facts"})


def public_day(poi, visit_date):
    """日级解析缺失时保留空结果，调用者不能回退到另一日期的已知价格或开放区间。"""
    return poi.public_days.get(visit_date.isoformat()) if poi.public_place_id else None


def planning_day(data):
    """规划/核验共享最小字段投影，保留实际使用事实的引用，不复制各人群整套原始结果。

    公告正文只用于解释，执行规则依赖已审核的 category/closure_scope，因此展示裁剪
    不改变业务判断；明确 text_truncated，完整原文仍可按保留的版本与字符位置查阅。
    """
    result = {key: data[key] for key in ("place_id", "visit_date", "opening", "ticket_group_minor",
        "ticket_breakdown", "reservation_status", "reservation_deadline_passed", "resolution_fingerprint", "fact_type")}
    if "evidence_id" in data:
        result["evidence_id"] = data["evidence_id"]
    used, notices, rules, references, reasons, warnings = set(data["opening"]["fact_ids"]), {}, [], {}, set(), set()
    for info in data["visitor_results"]:
        selected = info["ticket"]["selected"]
        if selected:
            used.update(selected["fact_ids"])
        used.update(info["reservation"]["fact_ids"])
        for notice in info["notices"]:
            used.add(notice["fact_id"])
            notices[notice["fact_id"]] = {**notice, "text": notice["text"][:400], "text_truncated": len(notice["text"]) > 400}
        rules.append({"audience": info["query"]["visitor"]["audience"], "rule": info["reservation"]})
        reasons.update(item["reason"] for item in info["excluded"])
        warnings.update(info["warnings"])
        for reference in info["facts"]:
            references[reference["fact_id"]] = reference
    result["source_refs"] = [{"fact_id": ref["fact_id"], "version": ref["version"], "fact_type": ref["fact_type"],
        "source": ref["source"], "source_url": ref["source_url"], "policy_version": ref["policy_version"],
        "last_checked_at": ref["last_checked_at"], "next_check_at": ref["next_check_at"]}
        for fact_id, ref in references.items() if fact_id in used]
    result.update(notices=list(notices.values()), reservation_rules=rules, excluded_reasons=sorted(reasons), warnings=sorted(warnings))
    return result
