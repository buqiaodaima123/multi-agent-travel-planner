"""两种预算入口共用的费用标准与规划预留；这里的标准是规划假设，不是市场报价。"""

from math import ceil

from app.domain.models import FactType, ItemType


# 单位均为人民币元：每间每晚住宿区间、每人每餐标准。城市实时价格由报价接入后替代。
SPENDING_STANDARDS = {
    "economy": {"label": "经济", "hotel_low": 180, "hotel_high": 320, "meal": 45},
    "standard": {"label": "适中", "hotel_low": 300, "hotel_high": 500, "meal": 75},
    "comfort": {"label": "舒适", "hotel_low": 500, "hotel_high": 900, "meal": 120},
}


def spending_standard(req):
    """从本次选择取得统一标准，离线规划和模型金额规范化使用相同值。"""
    return SPENDING_STANDARDS[req.spending_style.value]


def ticket_reserve(req):
    """未知票价时的显式规划预留，不将人均消费或模型猜价冒充门票报价。"""
    ceiling = {"economy": 80, "standard": 120, "comfort": 180}[req.spending_style.value]
    amount = ceiling / 2 * req.group_size
    return {"amount": amount, "low": 0, "high": ceiling * req.group_size,
            "note": f"票价未核验；门票估算预留 ¥{ceiling / 2:g}/人 × {req.group_size}人，参考 ¥0–{ceiling}/人/景点；非实际票价，待核实后替换"}


def accommodation_estimate(req, outbound=None, inbound=None):
    """按全组住宿总价或房间×晚数估算，已订但未知的实际账单仍保留缺项。"""
    nights = req.nights
    if not req.hotel.booked and outbound and inbound and outbound.arrive_hotel and inbound.leave_hotel:
        nights = max(0, (inbound.leave_hotel.date() - outbound.arrive_hotel.date()).days)
    supplied = req.hotel.resolved_total(nights)
    if req.hotel.booked:
        return {"amount": supplied, "low": supplied, "high": supplied, "estimated": False, "note": ""}
    if not nights:
        return {"amount": 0, "low": 0, "high": 0, "estimated": False, "note": "无住宿晚数，未计住宿费"}
    if supplied is not None:
        return {"amount": supplied, "low": supplied, "high": supplied, "estimated": True,
                "note": "住宿按用户提供的全组费用标准预留，尚未预订"}
    if not req._offline_demo:
        return {"amount": None, "low": None, "high": None, "estimated": False,
                "note": "未取得适用入住日期、房型和间数的酒店报价；住宿未计入，不能判断全程是否符合预算"}
    rooms = req.accommodation_rooms or max(1, ceil((req.travelers.adults + req.travelers.children) / 2))
    standard = spending_standard(req)
    low, high = standard["hotel_low"] * rooms * nights, standard["hotel_high"] * rooms * nights
    room_note = "用户指定房间数" if req.accommodation_rooms else "暂按每间2位成人/儿童分房，婴儿不另计房"
    return {"amount": (low + high) / 2, "low": low, "high": high, "estimated": True,
            "note": f"离线演示住宿按{standard['label']}标准 ¥{standard['hotel_low']}–{standard['hotel_high']}/间/晚 × {rooms}间 × {nights}晚；{room_note}，不是实际酒店报价"}


def planning_cost_guidance(req, outbound, inbound):
    """先预留往返、住宿和基础消费，再向规划器提供可用于活动的额度，避免只在最后查超支。"""
    lodging = accommodation_estimate(req, outbound, inbound)
    transport = sum(float(option.group_price or 0) for option in (outbound, inbound) if option)
    access = sum(float(step.cost) for option in (outbound,inbound) if option
                 for step in option.door_to_door if step.kind != 'main')
    meals = req.days * 2 * spending_standard(req)["meal"] * req.group_size
    local_transport = req.days * 100
    reserved = round(transport + access + float(lodging["amount"] or 0) + meals + local_transport, 2)
    limit = req.budget_limit_group()
    return {"mode": req.budget_mode.value, "limit_group": limit, "base_cost_reserve": reserved,
            "unknown_ticket_per_person": ticket_reserve(req)["amount"] / max(1, req.group_size),
            "activities_available": round(max(0, limit - reserved), 2) if limit is not None and lodging['amount'] is not None else None,
            "accommodation": lodging, "access_transfers": access, "meal_per_person": spending_standard(req)["meal"],
            "note": "餐饮和当地交通暂按消费标准预留，最终按行程条目汇总；" +
                    ("住宿报价未取得，当前仅为已知部分，不能计算剩余活动额度或宣称满足总预算" if lodging['amount'] is None else "住宿按已有费用计入")}


def add_estimate_details(budget, req, days, lodging):
    """计算已计入项目的参考区间；未知项目单独保留缺项，不填造价格。"""
    low, high = budget.total, budget.total
    reserved_tickets = [i for d in days for i in d.items if i.type == ItemType.SIGHT and "门票估算预留" in i.cost_note]
    if reserved_tickets:
        reserve = ticket_reserve(req)
        low -= sum(i.cost for i in reserved_tickets)
        high += reserve["high"] * len(reserved_tickets) - sum(i.cost for i in reserved_tickets)
        budget.estimated_categories.append("门票")
        budget.assumptions.append(f"{len(reserved_tickets)}个景点未取得适用票价，按消费标准计入门票预留；每个景点全组参考 ¥0–{reserve['high']:g}，实际可能超出该区间，已核验免费景点不预留")
    if lodging["note"]:
        budget.assumptions.append(lodging["note"])
    if lodging["estimated"]:
        budget.estimated_categories.append("住宿")
        low += lodging["low"] - budget.accommodation
        high += lodging["high"] - budget.accommodation
    for kind, label in ((ItemType.MEAL, "餐饮"), (ItemType.TRANSFER, "当地交通"), (ItemType.TRANSPORT, "当地交通")):
        amount = sum(item.cost for day in days for item in day.items
                     if item.type == kind and item.fact_type == FactType.MODEL_ESTIMATE)
        if amount:
            low -= amount * 0.2
            high += amount * 0.2
            budget.estimated_categories.append(label)
    budget.estimated_categories = list(dict.fromkeys(budget.estimated_categories))
    if "餐饮" in budget.estimated_categories:
        budget.assumptions.append(f"餐饮按每人每餐 ¥{spending_standard(req)['meal']}、实际安排的用餐次数估算，参考区间上下浮动20%")
    if "当地交通" in budget.estimated_categories:
        budget.assumptions.append("当地交通按行程中的接驳估算计入，参考区间上下浮动20%")
    budget.estimate_low, budget.estimate_high = round(max(0, low), 2), round(high, 2)
    return budget
