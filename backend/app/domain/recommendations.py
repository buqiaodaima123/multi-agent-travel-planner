"""将位置候选和费用预留分别提供给页面，不将地图信息当作报价。"""
from app.domain.costing import spending_standard


def recommendation_view(req, state, evidence, *, offline_demo=False):
    standard = spending_standard(req)
    result = {"hotels": [], "restaurants": [], "hotel_booked": req.hotel.booked}
    for key, kind in (("hotels", "hotel"), ("restaurants", "restaurant")):
        candidates = state.get(key) or [
            {**ev.payload, "evidence_id": ev.id} for ev in reversed(evidence)
            if ev.kind == kind and ev.status.value == "ok" and not ev.stale]
        seen = set()
        for candidate in candidates:
            name = candidate.get("name")
            if not name or name in seen:
                continue
            seen.add(name)
            point = candidate.get("location") or {}
            result[key].append({"name": name, "address": point.get("address") or "地址待补充",
                "location": point, "rating": candidate.get("rating"), "evidence_id": candidate.get("evidence_id"),
                "selected": kind == "hotel" and req.hotel.name == name,
                "estimate_low": (standard["hotel_low"] if offline_demo else None) if kind == "hotel" else standard["meal"] * .8,
                "estimate_high": (standard["hotel_high"] if offline_demo else None) if kind == "hotel" else standard["meal"] * 1.2,
                "price_note": ("离线演示费用，非实际房价" if offline_demo else "尚未取得对应日期、房型和间数的实时报价") if kind == "hotel" else "每人每餐费用预留，未查实时菜单价格",
                "source": candidate.get("source_name") or "高德地图 POI"})
            if len(result[key]) >= 4:
                break
    return result
