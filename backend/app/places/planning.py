"""D3 确定性检查：开放区间、已知闭馆、预约截止和全组费用，均不依赖模型自觉。"""

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from app.auth import current_actor
from app.domain.models import ItemType, PoiInfo, Severity, ValidationIssue
from app.places.bridge import place_evidence
from app.places.query import PlaceInfoService


def local_interval(interval):
    """地点时区转换成行程统一使用的北京时间朴素时间，不能直接丢弃时区偏移。"""
    zone = ZoneInfo("Asia/Shanghai")
    return tuple(datetime.fromisoformat(interval[key]).astimezone(zone).replace(tzinfo=None) for key in ("start", "end"))


def choose_interval(intervals, earliest, duration_minutes):
    """选择第一个完整容纳参观的区间，不跨午休缺口拼接游玩时长。"""
    for interval in intervals:
        left, right = local_interval(interval)
        start = max(left, earliest)
        end = start + timedelta(minutes=duration_minutes)
        if end <= right:
            return start, end
    return None


def validate_public_places(req, days, evidence, database, *, trip_id=""):
    """核验时重查发布链；数据已变化就要求返工，不静默替换引用或已锁定费用。"""
    service, actor = PlaceInfoService(database), current_actor()
    by_id = {item.id: item for item in evidence}
    issues, fresh = [], []
    for day in days:
        for item in day.items:
            if item.type != ItemType.SIGHT:
                continue
            poi = next((by_id[ref] for ref in item.evidence_ids if ref in by_id and by_id[ref].kind == "poi"), None)
            place_id = poi.payload.get("public_place_id") if poi else None
            if not place_id:
                continue
            data = service.group_info(actor, place_id, day.date, req.travelers)
            current = place_evidence(trip_id or poi.trip_id, PoiInfo(name=poi.title), data)
            fresh.append(current)
            def issue(code, message, severity=Severity.ERROR):
                """所有问题保留活动、日期及当前来源引用，供有限返工解释原因。"""
                issues.append(ValidationIssue(code=code, severity=severity, message=message, day_index=day.day_index,
                    item_id=item.id, evidence_ids=[current.id], fixable=severity == Severity.ERROR, source="rule"))
            if current.id not in item.evidence_ids:
                issue("public_place_reference_changed", f"“{item.title}”的日期、人数或公共事实已变化，请引用当前版本重新规划")
            opening = data["opening"]
            if opening["status"] == "closed":
                issue("public_place_closed", f"{day.date}“{item.title}”适用已核验闭馆安排")
            elif opening["status"] == "open":
                if not any(item.start >= left and item.end <= right for left, right in map(local_interval, opening["intervals"])):
                    issue("public_place_outside_hours", f"“{item.title}”未完整落在当天同一个开放时段内")
            else:
                issue("public_place_hours_unknown", f"“{item.title}”当天开放安排尚未确定，不能视为已核验", Severity.WARNING)
            expected = data["ticket_group_minor"]
            if expected is None:
                if not item.locked and "门票估算预留" not in item.cost_note and (item.cost != 0 or "票价未核验" not in item.cost_note):
                    issue("public_place_price_unknown", f"“{item.title}”价格条件不完整，不能使用估定价格或声称免费")
                issue("public_place_price_unverified", f"“{item.title}”全组门票尚未核验，预算不完整", Severity.WARNING)
            elif not item.locked and abs(item.cost - expected / 100) > 0.005:
                issue("public_place_cost_mismatch", f"“{item.title}”费用与适用票种按人数合计的金额不一致")
            if data["reservation_deadline_passed"]:
                issue("public_place_reservation_deadline", f"“{item.title}”预约办理截止日已过，当前没有已完成预约的依据")
            elif data["reservation_status"] != "not_required":
                issue("public_place_reservation_pending", f"“{item.title}”预约尚未确认，已知规则不等于已经预约", Severity.WARNING)
    return issues, fresh
