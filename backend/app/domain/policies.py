"""领域策略：必须由代码保证、不能只写在提示词里的业务规则。

为什么单独成模块：`rules.py` 负责"对一份草案做检查"，这里放"策略本身"——例如
"每天最多几个景点"这类阈值。把它放在提示词里等于把约束交给模型自觉：模型漏一次，
用户就得到一份看起来正常、实际超出节奏的行程。

本模块的规则必须：

* 纯函数、无 IO，便于单测与复用；
* 输出 `ValidationIssue`，与规则层同一形状，能直接进入"返工"回路；
* 消息里带具体数字（第几天、实际几个、上限几个），前端可直接展示。
"""

from __future__ import annotations

import re

from app.domain.models import DayPlan, ItemType, Severity, ValidationIssue

# 每日景点上限只在此处维护，记忆执行、离线规划、模型输入和确定性核验均引用它。
PACE_SIGHTS: dict[str, int] = {"relaxed": 2, "balanced": 3, "intensive": 4}

# 标题里的"游览/参观/前往"等动词不参与地点比较。
_VERB_PREFIX = re.compile(r"^(游览|参观|前往|步行前往|公交/地铁前往|打车前往|午餐：|晚餐：|午餐:|晚餐:)\s*")


def _place_name(item) -> str:
    """取比较用的地点名：优先坐标名，其次去掉动词前缀的标题。

    为什么不用标题直接比：同一地点在行程里会出现"前往 X"和"X"两条，
    标题不同但地点相同；按坐标名比较才能认出"同一家餐厅/同一个景点"。
    """
    if item.location and item.location.name:
        return item.location.name.strip()
    return _VERB_PREFIX.sub("", item.title.strip())


def _target_days(days: list[DayPlan], target_indexes: set[int] | None) -> list[DayPlan]:
    """只检查本次真正要产出的日期；局部修改时被冻结的旧日期不参与新增检查。"""
    if not target_indexes:
        return days
    return [day for day in days if day.day_index in target_indexes]


def check_meal_variety(
    days: list[DayPlan],
    *,
    target_indexes: set[int] | None = None,
) -> list[ValidationIssue]:
    """餐饮多样性：同一天两餐不得同一家；同一家在整个行程中不建议重复。

    为什么必须由代码检查：模型很容易把"距离近"理解成"每餐都去同一家"，
    实测出现过一天午餐+晚餐同一店、以及同一店在 5 天里出现 3 次。
    同一天重复是明确错误（可返工）；跨天重复只提醒——用户可能确实想再吃一次，
    而且离线演示的轮换策略也会跨天复用。
    """
    issues: list[ValidationIssue] = []
    occurrences: dict[str, list[tuple[int, str]]] = {}
    targets = {day.day_index for day in _target_days(days, target_indexes)}
    for day in days:
        meals = [item for item in day.items if item.type == ItemType.MEAL]
        names = [_place_name(item) for item in meals]
        for name in names:
            occurrences.setdefault(name, []).append((day.day_index, day.date.isoformat()))
        duplicates = {name for name in names if names.count(name) > 1}
        if not duplicates or day.day_index not in targets:
            continue
        for name in sorted(duplicates):
            issues.append(
                ValidationIssue(
                    code="meal_repeated_same_day",
                    severity=Severity.ERROR,
                    message=f"{day.date} 的两餐都安排在「{name}」，同一天不要重复同一家餐厅",
                    day_index=day.day_index,
                    fixable=True,
                    suggestion="午餐或晚餐换一家；优先选择当天活动区域内的候选餐厅",
                    source="rule",
                )
            )
    for name, entries in occurrences.items():
        distinct_days = sorted({day_index for day_index, _ in entries})
        if len(distinct_days) <= 1:
            continue
        # 跨天重复只提醒：整趟行程都吃同一家会显得敷衍，但不阻断计划。
        issues.append(
            ValidationIssue(
                code="meal_repeated_trip",
                severity=Severity.WARNING,
                message=(
                    "同一家餐厅在整个行程中出现 "
                    f"{len(entries)} 次（第 {', '.join(str(index + 1) for index in distinct_days)} 天）：{name}"
                ),
                day_index=distinct_days[0],
                fixable=True,
                suggestion="换一到两家不同风味的候选餐厅，避免每天都吃同一家",
                source="rule",
            )
        )
    return issues


def check_sight_uniqueness(
    days: list[DayPlan],
    *,
    target_indexes: set[int] | None = None,
) -> list[ValidationIssue]:
    """同一景点在行程中出现多次：涉及本次产出的日期时报错。

    实测出现过天安门广场在第 1、4 天各排一次、王府井在第 2、4 天各排一次；
    重复占用游玩时段，也让用户觉得系统没在认真规划。
    局部修改时，两个冻结旧日期之间的历史重复不算新增问题，不阻断本次提案。
    """
    issues: list[ValidationIssue] = []
    locations: dict[str, list[int]] = {}
    dates = {day.day_index: day.date for day in days}
    for day in days:
        for item in day.items:
            if item.type != ItemType.SIGHT:
                continue
            locations.setdefault(_place_name(item), []).append(day.day_index)
    targets = {day.day_index for day in _target_days(days, target_indexes)}
    for name, indexes in sorted(locations.items()):
        if len(indexes) <= 1:
            continue
        unique = sorted(set(indexes))
        if not targets.intersection(unique):
            continue
        if len(unique) == 1:
            message = f"{dates[unique[0]]} 同一天把景点「{name}」安排了 {len(indexes)} 次"
        else:
            message = (
                "景点「" + name + "」被安排了 " + str(len(indexes)) + " 次（第 "
                + "、".join(str(index + 1) for index in unique) + " 天）"
            )
        issues.append(
            ValidationIssue(
                code="sight_repeated",
                severity=Severity.ERROR,
                message=message,
                day_index=unique[0],
                fixable=True,
                suggestion="每个景点只安排一次，把重复时段换成同区域的其他候选",
                source="rule",
            )
        )
    return issues


def pace_sights_limit(pace_value: str) -> int:
    """按节奏给默认上限；未知节奏按"适中"处理（宁可多问一句，也不放宽）。"""
    return PACE_SIGHTS.get(pace_value, PACE_SIGHTS["balanced"])


def effective_sights_limit(pace_value: str, override: int | None = None) -> int:
    """已协调的限制优先，否则按统一节奏策略取默认值；无效上限明确失败。"""
    if override is not None:
        if override < 1:
            raise ValueError("每天景点上限必须大于零")
        return override
    return pace_sights_limit(pace_value)


def check_pace_capacity(
    days: list[DayPlan],
    *,
    limit: int,
    source: str = "memory",
) -> list[ValidationIssue]:
    """检查每天景点数是否超过上限。

    统计只算 `sight` 条目：交通、酒店、餐饮是系统或必需条目，不应吃掉配额。
    这个检查对离线与 LLM 两条路径都生效——之前只有离线规划器遵守上限，
    LLM 路径完全依赖提示词文字，等于没有约束。
    """
    issues: list[ValidationIssue] = []
    for day in days:
        sights = [item for item in day.items if item.type == ItemType.SIGHT]
        if len(sights) <= limit:
            continue
        issues.append(
            ValidationIssue(
                code="pace_capacity_exceeded",
                severity=Severity.ERROR,
                message=(
                    f"{day.date} 安排了 {len(sights)} 个景点，超过当前节奏上限 {limit} 个"
                    f"（来源：{'记忆限制' if source == 'memory' else '节奏设置'}）"
                ),
                day_index=day.day_index,
                fixable=True,
                suggestion=f"删减到 {limit} 个以内，或明确把本次节奏改为更紧凑",
                source="rule",
            )
        )
    return issues


# 接驳标题里的方式前缀；与 refresh_local_transfers 生成的标签保持同一套写法。
_TRANSFER_MODE_PREFIX = (("步行", "walk"), ("公交/地铁", "transit"), ("打车", "taxi"))


def _transfer_mode(title: str) -> str | None:
    """从「步行 17 分钟 → X」这类标题推断交通方式；推断不出返回 None。"""
    for label, mode in _TRANSFER_MODE_PREFIX:
        if title.startswith(label) or f"{label}前往" in title:
            return mode
    return None


def check_transfer_durations(
    days: list[DayPlan],
    travel_times: dict[str, dict] | None,
    *,
    target_indexes: set[int] | None = None,
) -> list[ValidationIssue]:
    """接驳时长必须与 `travel_times` 的路线估算相符（按地点名配对，双向可查）。

    为什么必须由代码检查：真实草案里出现过「公交/地铁前往景山公园」写成 47 分钟
    （路线估算约 10 分钟），凭空吃掉一个景点的时间；反过来也存在把跨城接驳写成
    10 分钟、让行程根本走不完的情况。路线本身是估算（model_estimate），所以用宽容忍，
    只抓"明显加料"和"明显不够"两种，其余交给用户看数字判断。

    比较口径：
    * 地点用坐标名，`前往 X` 与 `X` 视为同一地点；
    * 起终点按当前条目顺序推导，不依赖标题里的地点文字；
    * 方式不同（标题写步行、路线按打车估）时放宽 1.5 倍，避免把"走路更久"当错误。
    """
    issues: list[ValidationIssue] = []
    if not travel_times:
        return issues
    targets = {day.day_index for day in _target_days(days, target_indexes)}
    for day in days:
        if day.day_index not in targets:
            continue
        origin: str | None = None
        for item in sorted(day.items, key=lambda entry: entry.start):
            place = item.location.name.strip() if item.location and item.location.name else ""
            if item.type != ItemType.TRANSFER:
                if place:
                    origin = place
                continue
            destination = place or origin
            if not destination or not origin or destination == origin:
                origin = destination or origin
                continue
            route = (travel_times.get(f"{origin}|{destination}")
                     or travel_times.get(f"{destination}|{origin}"))
            if not route:
                # 没有路线证据时不猜：缺证据本身由路线/证据链提示，不在这里编造耗时。
                origin = destination
                continue
            estimated = int(route.get("minutes") or 0)
            planned = int((item.end - item.start).total_seconds() // 60)
            label = f"{origin} → {destination}"
            if estimated >= 10 and planned * 2 < estimated:
                issues.append(
                    ValidationIssue(
                        code="transfer_duration_short",
                        severity=Severity.WARNING,
                        message=f"{day.date}「{label}」只留了 {planned} 分钟，路线估算约 {estimated} 分钟",
                        day_index=day.day_index,
                        item_id=item.id,
                        fixable=True,
                        suggestion="按 travel_times 的耗时重排，或改用更快的交通方式",
                        source="rule",
                    )
                )
            route_mode = route.get("mode")
            factor = 1.5 if route_mode and _transfer_mode(item.title) not in (None, route_mode) else 1.0
            # 距离约束：3 公里写成 120 分钟，即使路线按打车估算只有 16 分钟，也明显不合理。
            # 用"步行 4 km/h + 缓冲"作为上界，避免把真正步行/等车的合理耗时误判为加料。
            distance = route.get("distance_km")
            walk_minutes = int(float(distance) / 4.0 * 60) if distance else 0
            excessive_limit = max(estimated * 3 * factor + 15, walk_minutes * 1.5 + 30)
            long_limit = max(estimated * 2 * factor + 10, walk_minutes + 15)
            if planned > excessive_limit and planned - estimated >= 30:
                issues.append(
                    ValidationIssue(
                        code="transfer_duration_excessive",
                        severity=Severity.ERROR,
                        message=(
                            f"{day.date}「{label}」用了 {planned} 分钟，路线估算约 {estimated} 分钟，"
                            "多出的时间没有依据"
                        ),
                        day_index=day.day_index,
                        item_id=item.id,
                        fixable=True,
                        suggestion="按 travel_times 的耗时填写接驳，等待/缓冲写在说明里而不是拉长条目",
                        source="rule",
                    )
                )
            elif planned >= long_limit:
                issues.append(
                    ValidationIssue(
                        code="transfer_duration_long",
                        severity=Severity.WARNING,
                        message=(
                            f"{day.date}「{label}」用了 {planned} 分钟，路线估算约 {estimated} 分钟"
                            + (f"（约 {distance} 公里）" if distance else "")
                        ),
                        day_index=day.day_index,
                        item_id=item.id,
                        fixable=True,
                        suggestion="确认是否把等待或休息并入了接驳条目；短距离可改步行并如实标注",
                        source="rule",
                    )
                )
            # 标签与耗时不符：标题写公交/地铁或打车，但耗时接近步行上界。
            # 真实草案里 3.1 公里的「公交/地铁」写了 47 分钟，恰好是步行速度；
            # 时间本身不离谱，离谱的是标注——改标题或按路线重排都能让用户看懂。
            if (distance and float(distance) <= 5 and walk_minutes >= 15
                    and _transfer_mode(item.title) not in (None, "walk")
                    and abs(planned - walk_minutes) <= max(5, walk_minutes * 0.25)):
                mode_label = {"walk": "步行", "transit": "公交/地铁", "taxi": "打车"}.get(
                    _transfer_mode(item.title) or "", "市内交通"
                )
                issues.append(
                    ValidationIssue(
                        code="transfer_mode_mismatch",
                        severity=Severity.WARNING,
                        message=(
                            f"{day.date}「{label}」标注为{mode_label}，"
                            f"但 {planned} 分钟接近步行耗时（约 {walk_minutes} 分钟）"
                        ),
                        day_index=day.day_index,
                        item_id=item.id,
                        fixable=True,
                        suggestion="若确实步行请在标题注明步行；否则按 travel_times 的耗时重排",
                        source="rule",
                    )
                )
            origin = destination
    return issues
