"""明确的简短条件更新走规则；复杂或有歧义的句子交给协调器。"""
from __future__ import annotations

import re
from typing import Any

from app.domain.models import TripRequirements

EXECUTE = re.compile(r"(?:开始规划|开始安排|生成方案|生成行程|更新方案|重新规划|应用刚才的修改|把刚才的修改应用进去|按最新条件重新规划)")
LABELS = {"budget": "预算", "budget_mode": "预算方式", "budget_scope": "预算口径", "allowed_modes": "往返交通",
          "spending_style": "消费标准", "hotel": "住宿", "pace": "游玩节奏", "travelers": "同行人数",
          "start_date": "出发日期", "end_date": "返程日期", "duration_days": "旅行天数", "origin_city": "出发地",
          "destination_city": "目的地", "destination_region": "目的地区域", "destination_landmarks": "必去景点",
          "earliest_departure": "最早出发", "latest_return": "最晚返回（到站／落地）", "local_transport_preference": "市内交通",
          "interests": "兴趣", "notes": "备注", "additional_requirements": "其他要求", "purchased": "已购票"}


def quick_patch(message: str, req: TripRequirements) -> dict[str, Any] | None:
    patch: dict[str, Any] = {}
    parts = [p.strip() for p in re.split(r"[，,。；;！!\n]", message) if p.strip()]
    if not parts:
        return None
    for part in parts:
        if part in {'不限换乘','换乘不限','不限制换乘次数','取消换乘限制','不要求直达'}:
            patch['max_transfers']=None
            continue
        if part in {'只要直达','只坐直达','必须直达'}:
            patch['max_transfers']=0
            continue
        if re.fullmatch(r"(?:并|然后)?(?:请|帮我)?(?:按最新条件)?(?:开始规划|开始安排|生成方案|生成行程|更新方案|重新规划|应用刚才的修改|把刚才的修改应用进去)", part):
            continue
        budget = re.fullmatch(r"(?:(人均|总)(?:预算)?|预算)(?:改成|改为|调整为|只有|是|为)?\s*(\d+(?:\.\d+)?)\s*(万)?(?:元|块)?", part)
        if budget:
            patch.update(budget=float(budget[2]) * (10000 if budget[3] else 1), budget_mode="known")
            if budget[1]:
                patch["budget_scope"] = "per_person" if budget[1] == "人均" else "total"
            continue
        if re.fullmatch(r"(?:来回|往返)?(?:也|还)?可以(?:坐)?(火车|飞机)", part):
            mode = "train" if "火车" in part else "flight"
            patch["allowed_modes"] = list(dict.fromkeys(patch.get("allowed_modes", req.allowed_modes) + [mode]))
            continue
        if re.fullmatch(r"(?:来回|往返)?只(?:能)?坐(火车|飞机)", part):
            patch["allowed_modes"] = ["train" if "火车" in part else "flight"]
            continue
        choices = {"酒店便宜点": {"spending_style": "economy"}, "酒店便宜一点": {"spending_style": "economy"},
                   "公共交通优先": {"local_transport_preference": "public"}, "打车优先": {"local_transport_preference": "taxi"},
                   "轻松一点": {"pace": "relaxed"}, "预算还没想好": {"budget_mode": "estimate"},
                   "先帮我估算费用": {"budget_mode": "estimate"}}
        if part in choices:
            patch.update(choices[part])
            continue
        party = re.fullmatch(r"(?:同行|改为|一共)?\s*(\d+)\s*(?:位|名|个)?成人(?:和|、|及)?\s*(?:(\d+)\s*(?:位|名|个)?儿童)?", part)
        if party:
            patch['travelers'] = {'adults': int(party[1])}
            if party[2] is not None:
                patch['travelers']['children'] = int(party[2])
            continue
        dates = re.fullmatch(r"(20\d{2}-\d{2}-\d{2})(?:至|到|~)(20\d{2}-\d{2}-\d{2})", part)
        if dates:
            from datetime import date
            start, end = date.fromisoformat(dates[1]), date.fromisoformat(dates[2])
            patch.update(start_date=start.isoformat(), end_date=end.isoformat(), duration_days=(end-start).days+1)
            continue
        return None
    return patch


def quick_revision(message, total_days):
    from app.agents.coordinator import _extract_revision_scope
    # 只处理明确的单日简短指令，混合预算／日期等修改继续交协调器。
    if re.fullmatch(r"(?:只改)?第[一二两三四五六七八九十\d]+天(?:改成|改为|安排|减少|少走|轻松).{1,24}(?:[，,]其他日期(?:别动|不变))?[。！]?", message) and not re.search(r"预算|\d{4}-|酒店|人数|成人|儿童", message):
        scope = _extract_revision_scope(message, total_days)
        if scope and all(0 <= i < total_days for i in scope):
            return scope
    return []


def changes(current: dict, baseline: dict) -> list[dict]:
    ignored = {"preference_overrides", "destination_details"}
    return [{"field": key, "label": LABELS.get(key, key), "before": baseline.get(key), "after": value}
            for key, value in current.items() if key not in ignored and value != baseline.get(key)]


# 依赖表：哪一类条件变化会影响哪个组件的计算结果。变化的影响范围由这里决定，
# 不默认“任何条件变化都重新查询全部交通/资料”。
TRANSPORT_FIELDS = {
    "origin_city", "destination_city", "destination_region", "start_date", "end_date",
    "duration_days", "earliest_departure", "latest_return", "travelers", "allowed_modes",
    "hubs", "max_transfers", "purchased", "home_location",
}
RESEARCH_COMPONENTS = {
    "pois": {"destination_city", "destination_landmarks", "interests", "pace"},
    "restaurants": {"destination_city", "destination_landmarks", "additional_requirements", "notes"},
    "hotels": {"destination_city", "hotel"},
    "weather": {"destination_city", "start_date", "end_date"},
    "routes": {"destination_city", "hotel", "local_transport_preference"},
}
BUDGET_FIELDS = {"budget", "budget_mode", "budget_scope", "spending_style", "accommodation_rooms",
                 "travelers", "hotel", "duration_days"}


def recalc_scope(fields: list[str]) -> dict:
    """按字段依赖给出本次需要重算的组件；用于跳过无关查询与说明更新范围。"""
    changed = {field for field in fields if field}
    return {
        "fields": sorted(changed),
        "transport": bool(changed & TRANSPORT_FIELDS),
        "research": sorted(name for name, deps in RESEARCH_COMPONENTS.items() if changed & deps),
        "budget": bool(changed & BUDGET_FIELDS),
        # 任何条件变化都要重新检查日程与硬条件，但不必重新生成全部文档/报价。
        "itinerary": True,
        "reason": ("交通条件变化，需要重新查询往返班次" if changed & TRANSPORT_FIELDS else
                   "交通条件未变化，复用当前往返班次，只更新受影响的部分"),
    }


def answer_existing(view: dict, message: str) -> str:
    """只引用当前结果，不把假设写成用户选择或编造未查询的差价。"""
    transport = view.get("transport") or {}
    lines = []
    for key, label in (("outbound", "去程"), ("return", "返程")):
        plan = transport.get(key) or {}
        selected = next((item for item in plan.get("options", []) if item.get("id") == plan.get("recommended_id")), {})
        if selected:
            lines.append(f"{label}当前推荐：{selected.get('mode', '')}，费用{selected.get('total_price', '待核验')}元。")
    if message.startswith(("如果", "假如")):
        return "这是方案比较，条件保持原样。" + "".join(lines) + "目前没有足够的同口径报价确认差价。确定采用新交通方式时，可以说“只坐火车”，再点击更新方案。"
    return "当前选择会综合出发／返家时间、可用报价和预算约束。" + "".join(lines) + "可在往返交通中查看候选、门到门耗时及排除原因。"
