"""门到门时间：接驳、进站/值机、干线、出站/行李与入住策略的唯一计算入口。

交通选项、行程里的系统条目以及核验输入都消费这里生成的同一份步骤，避免出现
“家→车站”刚好卡在发车时刻、返程用一个固定 30 分钟跨城到家之类的分叉计算。

本模块只做确定性算术。需要真实路线时由调用方传入 `TransferPlan`；没有依据时
明确标记为估算或缺失，绝不把估算写成精确时间。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from app.domain.models import FactType, TransportOffer

ACCESS_HOME_MINUTES = {"flight": 50, "train": 30, "bus": 30}
ACCESS_HOTEL_MINUTES = {"flight": 55, "train": 40, "bus": 35}
CHECKIN_MINUTES = {"flight": 90, "train": 30, "bus": 20}
# 出站、取行李与到达大厅到交通层的时间；跨城末段接驳必须在此之后另算。
DEBOARD_MINUTES = {"flight": 30, "train": 10, "bus": 5}
DEFAULT_ACCESS_MINUTES = 40
DEFAULT_CHECKIN_MINUTES = 45
DEFAULT_DEBOARD_MINUTES = 10
HOTEL_CHECKIN_MINUTES = 25
BAGGAGE_DROP_MINUTES = 15
# 常规入住时段；早于此时间不能直接写成“已入住”。
NORMAL_CHECKIN_FROM = time(14, 0)
TRANSFER_MODES = {"taxi", "transit", "walk", "train", "bus"}


def access_home_minutes(mode: str) -> int:
    return ACCESS_HOME_MINUTES.get(mode, DEFAULT_ACCESS_MINUTES)


def access_hotel_minutes(mode: str) -> int:
    return ACCESS_HOTEL_MINUTES.get(mode, DEFAULT_ACCESS_MINUTES)


def checkin_minutes(mode: str) -> int:
    return CHECKIN_MINUTES.get(mode, DEFAULT_CHECKIN_MINUTES)


def deboard_minutes(mode: str) -> int:
    return DEBOARD_MINUTES.get(mode, DEFAULT_DEBOARD_MINUTES)


@dataclass(frozen=True)
class TransferPlan:
    """一段接驳的耗时依据。

    `verified` 只表示拿到了可追溯的路线依据；`cross_city` 表示该段不是市内接驳，
    不能套用市内标准耗时；`reference_point` 表示目标只是城市参考点，不是用户实际地址。
    """

    minutes: int | None = None
    mode: str = "taxi"
    evidence_id: str = ""
    verified: bool = False
    cross_city: bool = False
    reference_point: bool = False
    note: str = ""
    cost: float = 0.0
    failure_reason: str = ""

    @property
    def usable(self) -> bool:
        return self.minutes is not None and self.minutes >= 0


@dataclass
class DoorToDoor:
    leave_home: datetime | None = None
    arrive_hotel: datetime | None = None
    leave_hotel: datetime | None = None
    arrive_home: datetime | None = None
    total_minutes: int = 0
    steps: list[dict[str, Any]] = field(default_factory=list)
    pending: list[dict[str, Any]] = field(default_factory=list)
    home_arrival_estimated: bool = False
    hotel_checkin_confirmed: bool = True


def _step(kind: str, label: str, start: datetime, end: datetime, *, mode: str = "",
          fact_type: FactType = FactType.MODEL_ESTIMATE, evidence_id: str = "",
          cost: float = 0.0, note: str = "") -> dict[str, Any]:
    if end <= start:
        end = start + timedelta(minutes=1)
    return {"kind": kind, "label": label, "start": start, "end": end, "mode": mode,
            "fact_type": fact_type, "evidence_id": evidence_id, "cost": round(float(cost or 0), 2),
            "note": note}


def _info(code: str, message: str, *, severity: str = "info", **extra: Any) -> dict[str, Any]:
    return {"code": code, "message": message, "severity": severity, **extra}


def _transfer(direction_label: str, plan: TransferPlan, *, default_minutes: int, cross_city: bool) -> TransferPlan:
    """缺省接驳只在市内范围使用标准耗时，并保留“估算”标记。"""
    if plan.usable:
        return plan
    if cross_city:
        return plan
    return TransferPlan(minutes=default_minutes, mode=plan.mode or "taxi", evidence_id=plan.evidence_id,
                        verified=plan.verified, cross_city=False,
                        note=plan.note or f"{direction_label}按市内标准耗时估算，未取得该点路线依据",
                        cost=plan.cost)


def _main_steps(segments: list[TransportOffer], connections: dict[str, TransferPlan] | None = None) -> list[dict[str, Any]]:
    """干线班次与站间换乘：换乘等待/站间移动单独成段，不混进干线时间。"""
    steps: list[dict[str, Any]] = []
    previous: TransportOffer | None = None
    for index, segment in enumerate(segments):
        if previous is not None:
            same_station = bool(previous.to_station) and previous.to_station == segment.from_station
            label = (f"在{previous.to_city}站内换乘/候车" if same_station
                     else f"在{previous.to_city}换乘：{previous.to_station or '到达站'} → {segment.from_station or '出发站'}")
            route = (connections or {}).get(f"connection_{index}")
            if not same_station and route and route.usable and route.verified:
                start = previous.arrive + timedelta(minutes=deboard_minutes(previous.mode))
                end = start + timedelta(minutes=route.minutes)
                steps.append(_step("deboard", "换乘出站/取行李", previous.arrive, start))
                steps.append(_step("transfer", label, start, end, mode=route.mode,
                                   fact_type=FactType.TOOL_FACT, evidence_id=route.evidence_id,
                                   cost=route.cost, note=route.note))
                if end < segment.depart:
                    steps.append(_step("checkin", "换乘进站安检/候车", end, segment.depart))
            else:
                steps.append(_step(
                    "transfer", label, previous.arrive, segment.depart, mode="transit",
                    note="站内候车" if same_station else "含出站、站间移动与再次进站；站间路线未查询，费用未计入"))
        steps.append(_step("main", f"{segment.code} {segment.from_city}→{segment.to_city}",
                           segment.depart, segment.arrive, mode=segment.mode,
                           fact_type=segment.fact_type, note=f"{segment.cabin}"))
        previous = segment
    return steps


def outbound_timeline(
    segments: list[TransportOffer],
    *,
    access: TransferPlan | None = None,
    to_hotel: TransferPlan | None = None,
    hotel_checkin_from: time = NORMAL_CHECKIN_FROM,
    connections: dict[str, TransferPlan] | None = None,
) -> DoorToDoor:
    """去程：家 → 出发站（含进站缓冲）→ 干线 → 出站 → 酒店（含入住策略）。"""
    result = DoorToDoor()
    if not segments:
        return result
    first, last = segments[0], segments[-1]
    access = _transfer("家到出发站", access or TransferPlan(), default_minutes=access_home_minutes(first.mode),
                       cross_city=bool(access and access.cross_city))
    checkin = checkin_minutes(first.mode)
    station_arrival = first.depart - timedelta(minutes=checkin)
    if access.minutes is None:
        result.pending.append(_info("origin_transfer_unverified", "家到出发站的接驳耗时未取得依据，未安排离家时间",
                                    severity="warning"))
        return result
    result.leave_home = station_arrival - timedelta(minutes=access.minutes)
    result.steps.append(_step("access", f"从家前往{first.from_station or '机场/车站'}", result.leave_home,
                              station_arrival, mode=access.mode, evidence_id=access.evidence_id,
                              fact_type=FactType.TOOL_FACT if access.verified else FactType.MODEL_ESTIMATE,
                              cost=access.cost, note=access.note))
    result.steps.append(_step("checkin", f"进站安检/值机（提前 {checkin} 分钟）", station_arrival, first.depart,
                              mode=first.mode, fact_type=FactType.MODEL_ESTIMATE,
                              note="机场/车站要求的最晚到达时间，不含购物与休息"))
    if not access.verified:
        result.pending.append(_info("origin_transfer_estimated", "家到出发站按标准耗时估算，未核实实际路线",
                                    origin=first.from_station))
    result.steps.extend(_main_steps(segments, connections))
    deboard = deboard_minutes(last.mode)
    after_arrival = last.arrive + timedelta(minutes=deboard)
    result.steps.append(_step("deboard", f"在{last.to_station or '到达站'}出站/取行李", last.arrive, after_arrival,
                              mode=last.mode, note=f"按 {deboard} 分钟出站缓冲计算"))
    to_hotel = _transfer("到达站到酒店", to_hotel or TransferPlan(), default_minutes=access_hotel_minutes(last.mode),
                         cross_city=bool(to_hotel and to_hotel.cross_city))
    if to_hotel.minutes is None:
        result.pending.append(_info("hotel_transfer_unverified", "到达站到酒店的接驳耗时未取得依据，未安排入住时间",
                                    severity="warning", station=last.to_station))
        return result
    hotel_arrival = after_arrival + timedelta(minutes=to_hotel.minutes)
    result.steps.append(_step("transfer", f"从{last.to_station or '到达站'}前往酒店", after_arrival, hotel_arrival,
                              mode=to_hotel.mode, evidence_id=to_hotel.evidence_id,
                              fact_type=FactType.TOOL_FACT if to_hotel.verified else FactType.MODEL_ESTIMATE,
                              cost=to_hotel.cost, note=to_hotel.note))
    if not to_hotel.verified:
        result.pending.append(_info("hotel_transfer_estimated", "到达站到酒店按标准耗时估算，未核实实际路线",
                                    station=last.to_station))
    if hotel_arrival.time() < hotel_checkin_from:
        result.hotel_checkin_confirmed = False
        ready = hotel_arrival + timedelta(minutes=BAGGAGE_DROP_MINUTES)
        result.steps.append(_step("hotel", "到达酒店寄存行李（正常入住约 14:00 后，提前入住需现场确认）",
                                  hotel_arrival, ready, fact_type=FactType.MODEL_ESTIMATE,
                                  note="早到只登记寄存，不代表已经入住；提前入住与房型以酒店现场为准"))
        result.pending.append(_info("hotel_checkin_not_confirmed",
                                    "到达早于常规入住时间，已安排寄存行李，未视为已确认入住"))
    else:
        ready = hotel_arrival + timedelta(minutes=HOTEL_CHECKIN_MINUTES)
        result.steps.append(_step("hotel", "办理入住", hotel_arrival, ready, fact_type=FactType.MODEL_ESTIMATE,
                                  note="入住办理时间按前台常规流程估算"))
    result.arrive_hotel = ready
    result.total_minutes = int((result.arrive_hotel - result.leave_home).total_seconds() // 60)
    return result


def return_timeline(
    segments: list[TransportOffer],
    *,
    from_hotel: TransferPlan | None = None,
    home: TransferPlan | None = None,
    connections: dict[str, TransferPlan] | None = None,
) -> DoorToDoor:
    """返程：酒店 → 车站（含进站缓冲）→ 干线 → 出站 → 家。"""
    result = DoorToDoor()
    if not segments:
        return result
    first, last = segments[0], segments[-1]
    from_hotel = _transfer("酒店到车站", from_hotel or TransferPlan(),
                           default_minutes=access_hotel_minutes(first.mode),
                           cross_city=bool(from_hotel and from_hotel.cross_city))
    checkin = checkin_minutes(first.mode)
    if from_hotel.minutes is None:
        result.pending.append(_info("hotel_departure_transfer_unverified",
                                    "酒店到出发站的接驳耗时未取得依据，未安排离店时间", severity="warning"))
        return result
    result.leave_hotel = first.depart - timedelta(minutes=checkin + from_hotel.minutes)
    result.steps.append(_step("transfer", f"从酒店前往{first.from_station or '车站/机场'}",
                              result.leave_hotel, result.leave_hotel + timedelta(minutes=from_hotel.minutes),
                              mode=from_hotel.mode, evidence_id=from_hotel.evidence_id,
                              fact_type=FactType.TOOL_FACT if from_hotel.verified else FactType.MODEL_ESTIMATE,
                              cost=from_hotel.cost, note=from_hotel.note))
    result.steps.append(_step("checkin", f"进站安检/值机（提前 {checkin} 分钟）",
                              first.depart - timedelta(minutes=checkin), first.depart, mode=first.mode,
                              fact_type=FactType.MODEL_ESTIMATE))
    if not from_hotel.verified:
        result.pending.append(_info("hotel_departure_transfer_estimated", "酒店到出发站按标准耗时估算，未核实实际路线"))
    result.steps.extend(_main_steps(segments, connections))
    deboard = deboard_minutes(last.mode)
    after_arrival = last.arrive + timedelta(minutes=deboard)
    result.steps.append(_step("deboard", f"在{last.to_station or '到达站'}出站/取行李", last.arrive, after_arrival,
                              mode=last.mode, note=f"按 {deboard} 分钟出站缓冲计算"))
    home = _transfer("到达到家", home or TransferPlan(), default_minutes=access_home_minutes(last.mode),
                     cross_city=bool(home and home.cross_city))
    if home.minutes is None:
        if home.cross_city:
            # 跨城到站不能用市内接驳时间推断到家；必须补查路线或让用户选择。
            result.pending.append(_info(
                "intercity_home_transfer_unverified",
                f"返程到达{last.to_station or last.to_city}，末段不是市内接驳，缺回到出发城市的路线依据，"
                "不能推算出精确到家时间",
                severity="error", station=last.to_station, city=last.to_city, failure_reason=home.failure_reason))
        else:
            result.pending.append(_info("home_transfer_unverified",
                                        "到达站到家的接驳耗时未取得依据，未推算出到家时间",
                                        severity="warning", station=last.to_station))
        result.home_arrival_estimated = True
        return result
    result.arrive_home = after_arrival + timedelta(minutes=home.minutes)
    result.steps.append(_step("transfer", f"从{last.to_station or '到达站'}回到出发城市住处", after_arrival,
                              result.arrive_home, mode=home.mode, evidence_id=home.evidence_id,
                              fact_type=FactType.TOOL_FACT if home.verified else FactType.MODEL_ESTIMATE,
                              cost=home.cost, note=home.note))
    result.home_arrival_estimated = (not home.verified) or home.reference_point
    if home.reference_point:
        result.pending.append(_info(
            "home_transfer_reference_point",
            "末端目标使用出发城市参考点，未使用实际家庭地址；到家时间仅为可选接驳估算，不参与班次最晚返回限制，"
            "不是精确上门时间",
            severity="info", station=last.to_station))
    elif not home.verified:
        result.pending.append(_info("home_transfer_estimated",
                                    "到家时间按市内标准耗时估算，未核实实际地址与路线；不构成精确到家承诺",
                                    station=last.to_station))
    result.total_minutes = int((result.arrive_home - result.leave_hotel).total_seconds() // 60)
    return result
