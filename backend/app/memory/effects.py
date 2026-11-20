"""把已确认的硬限制翻译成确定性执行，而不是只塞进提示词。

没有这一层会发生什么：记忆检索把"不坐夜班航班"读出来了，但交通候选筛选、每日景点
容量都不看它，用户仍然收到红眼航班——记忆变成了装饰。本模块只翻译**有把握**的表述：

* 能确定映射的（夜班、只坐火车、直达、少换乘、少走路、节奏）→ 结构化筛选条件；
* 不能确定的（"酒店要靠近地铁"）→ 记为 `unapplied`，并明确说明"已读取但未执行"。

为什么不用模型来判断"这句话能不能执行"：执行与否必须是可预测、可测试的。
规则只匹配完整子句；无法识别的剩余内容单独记录未执行，不能靠关键词猜测用户意图。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.domain.models import TransportFilters, TripRequirements
from app.domain.policies import PACE_SIGHTS, pace_sights_limit
from app.memory.aliases import VALUE_ALIASES
from app.memory.contracts import MemoryEffect, MemoryHit, MemoryResult

# 夜班/红眼：起飞或到达落在当地 00:00-05:59 视为夜间出行。
_NIGHT_RE = re.compile(
    r"(?:不坐|不乘坐|不接受|不要|避免|拒绝)(?:夜班(?:航班|班次)?|红眼(?:航班)?|夜间(?:航班|班次)|凌晨(?:航班|班次))"
)
_TRAIN_ONLY = frozenset({"train", "火车", "只坐火车", "只坐铁路", "仅乘坐铁路"})
_NO_FLIGHT = frozenset({"不坐飞机", "不乘坐飞机", "不飞"})
_FLIGHT_ONLY = frozenset({"flight", "飞机", "只坐飞机", "仅乘坐飞机", "只接受航班"})
_DIRECT = frozenset({"direct", "直达", "直飞", "不中转", "不要中转", "不换乘", "不接受换乘", "只坐直达", "必须直达"})
_FEWER_TRANSFER = frozenset({"少换乘", "少中转"})
_LESS_WALK = frozenset({"少走路", "少步行", "减少步行", "不想走太多"})


def _clauses(value: str) -> list[str]:
    """只拆明确的并列子句；不删否定词、程度词或限定词，保留其业务含义。"""
    return [re.sub(r"\s+", "", clause).casefold() for clause in re.split(r"[，,。；;、\n]+", value) if clause.strip()]


@dataclass
class MemoryEffects:
    """一次运行里记忆产生的可执行影响；`applied` 会进执行记录与工作区视图。"""

    filters: TransportFilters = field(default_factory=TransportFilters)
    max_sights_per_day: int | None = None
    applied: list[MemoryEffect] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "transport_filters": self.filters.model_dump(mode="json"),
            "max_sights_per_day": self.max_sights_per_day,
            "applied": [effect.model_dump(mode="json") for effect in self.applied],
        }


def _applied(hit: MemoryHit, target: str, detail: str, rule: str) -> MemoryEffect:
    return MemoryEffect(
        memory_id=hit.memory_id, key=hit.key, value=hit.value,
        target=target, detail=detail, rule=rule,  # type: ignore[arg-type]
    )


def _unapplied(hit: MemoryHit, reason: str) -> MemoryEffect:
    return MemoryEffect(
        memory_id=hit.memory_id, key=hit.key, value=hit.value, target="unapplied",
        reason=reason, rule="unapplied",
    )


def _pace_cap_from(value: str) -> int | None:
    # 执行器只认完整别名；“轻松或紧凑均可”等复合句不能被子串匹配成硬上限。
    text = value.strip().casefold()
    for canonical, aliases in VALUE_ALIASES["pace"].items():
        if text == canonical or text in aliases:
            return pace_sights_limit(canonical)
    return None


def interpret_effects(
    result: MemoryResult,
    req: TripRequirements,
    *,
    conflicting_keys: set[str] | None = None,
) -> MemoryEffects:
    """把检索出的硬限制翻译成交通筛选与景点容量。

    只处理 `constraints`：普通偏好是软信号，交给提示词，不做确定性执行——
    否则"我喜欢博物馆"会被错误地理解成"只能去博物馆"。

    两侧的优先级固定：
    1. 本次明确要求只优先于软偏好；与硬限制有分歧时必须由工作流先澄清；
    2. 同一属性存在待澄清冲突时**不执行**（见 `conflicting_keys`），避免猜错；
    3. 只有能识别的表述才执行，其余显式记为 unapplied。
    """
    effects = MemoryEffects()
    blocked = set(conflicting_keys or ())
    explicit_pace = req.preference_overrides.get("pace")
    if explicit_pace:
        # 用户本次明确选择的节奏先占位，长期限制只能在它之上收紧。
        effects.max_sights_per_day = _pace_cap_from(explicit_pace)

    for hit in result.constraints:
        key = hit.key
        value = hit.value
        if key in blocked:
            effects.applied.append(_unapplied(hit, "本次存在待澄清的分歧，暂不执行该限制"))
            continue

        if key == "pace":
            cap = _pace_cap_from(value)
            if cap is None:
                effects.applied.append(_unapplied(hit, "无法把该节奏表述映射为每天景点上限"))
                continue
            effects.max_sights_per_day = (
                cap if effects.max_sights_per_day is None else min(effects.max_sights_per_day, cap)
            )
            effects.applied.append(_applied(hit, "planner", f"每天最多 {cap} 个景点", "pace_cap"))
            continue

        if key == "transport" or key.startswith("transport_"):
            for clause in _clauses(value):
                flags = effects.filters
                if _NIGHT_RE.fullmatch(clause):
                    # “航班”只约束飞机；不带交通方式的夜班限制作用于所有班次。
                    modes = ["flight"] if "航班" in clause else []
                    if not flags.avoid_night:
                        flags.night_modes = modes
                    elif not flags.night_modes or not modes:
                        flags.night_modes = []
                    else:
                        flags.night_modes = sorted(set(flags.night_modes) | set(modes))
                    flags.avoid_night = True
                    effects.applied.append(_applied(hit, "transport", "排除限定交通方式中凌晨起降的班次", "avoid_night"))
                elif clause in _TRAIN_ONLY or clause in _FLIGHT_ONLY:
                    modes = {"train"} if clause in _TRAIN_ONLY else {"flight"}
                    # None 表示没有额外限制；空集合表示交集无解，不能再当成“不筛选”。
                    flags.allowed_modes = sorted(modes if flags.allowed_modes is None else set(flags.allowed_modes) & modes)
                    effects.applied.append(_applied(hit, "transport", "交通方式取所有适用限制的交集", "allowed_modes"))
                elif clause in _NO_FLIGHT:
                    # “不飞”只排除飞机，不能额外推导成只坐火车（用户也可能允许大巴）。
                    flags.excluded_modes = sorted(set(flags.excluded_modes) | {"flight"})
                    effects.applied.append(_applied(hit, "transport", "排除飞机，其他交通方式仍按本次需求筛选", "allowed_modes"))
                elif clause in _DIRECT or clause in _FEWER_TRANSFER:
                    limit = 0 if clause in _DIRECT else 1
                    flags.max_transfers = limit if flags.max_transfers is None else min(flags.max_transfers, limit)
                    effects.applied.append(_applied(hit, "transport", f"换乘次数上限 {limit} 次，合并时取更严格值", "max_transfers"))
                else:
                    effects.applied.append(_unapplied(hit, f"未识别完整交通限制子句“{clause}”；未转换为筛选条件"))
            continue

        if key in {"mobility", "accessibility"}:
            for clause in _clauses(value):
                if clause in _LESS_WALK:
                    base = effects.max_sights_per_day
                    if base is None:
                        base = pace_sights_limit(req.pace.value)
                    limit = min(base, PACE_SIGHTS["relaxed"])
                    effects.max_sights_per_day = limit
                    effects.applied.append(_applied(hit, "planner", f"每天最多 {limit} 个景点；实际步行距离仍待核验", "less_walking"))
                else:
                    # 景点数量不能证明无楼梯或轮椅可达，缺少路线/设施数据时如实标未执行。
                    effects.applied.append(_unapplied(hit, f"子句“{clause}”尚未接入景点设施/路线核验"))
            continue

        # 其余属性（酒店区域、饮食等）本版没有确定性执行器：如实标记未执行，不做假执行。
        effects.applied.append(
            _unapplied(hit, "该属性本版没有确定性执行器，仅作为偏好提示交给规划 Agent")
        )
    return effects


def apply_transport_report(effects: MemoryEffects, report: list[dict[str, object]]) -> MemoryEffects:
    """把交通层实际排除的候选写回对应影响点。

    这是"能解释记忆如何影响规划"的关键：不只说"已应用不坐夜班"，而是给出
    "排除了 2 个候选：MU1234、CA5678"。报告来自工具执行，不是模型自述。
    """
    by_rule = {str(item.get("rule")): item for item in report if item.get("rule")}
    for effect in effects.applied:
        payload = by_rule.get(effect.rule)
        if not payload:
            continue
        codes = [str(code) for code in payload.get("codes") or []]
        effect.removed = list(dict.fromkeys(effect.removed + codes))
        if codes:
            effect.detail = f"{effect.detail}，已排除 {payload.get('count', len(codes))} 个候选"
    return effects


def merge_effects(existing: list[dict], incoming: list[dict]) -> list[dict]:
    """按 `(memory_id, rule)` 合并多个节点的影响点。

    为什么需要合并：交通节点会回填"排除了哪些班次"，而规划节点会重新读一次记忆、
    再算一遍同一条限制。直接覆盖会让已经取到的候选编号丢失，前端就只能看到
    "已应用"却看不到"改了什么"。合并时保留先到的 removed/detail，后来的只补充缺失项。
    """
    merged: dict[tuple[object, object], dict] = {}
    for item in existing:
        merged[(item.get("memory_id"), item.get("rule"))] = dict(item)
    for item in incoming:
        key = (item.get("memory_id"), item.get("rule"))
        if key in merged:
            previous = merged[key]
            merged[key] = {
                **item,
                "removed": previous.get("removed") or item.get("removed") or [],
                "detail": previous.get("detail") or item.get("detail") or "",
            }
        else:
            merged[key] = dict(item)
    return list(merged.values())
