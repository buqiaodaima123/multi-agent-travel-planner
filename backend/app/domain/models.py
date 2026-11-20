"""领域模型。

所有金额单位为人民币元；时间使用本地朴素时间（Asia/Shanghai），
日期与时间分开保存，避免跨时区歧义。
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import computed_field, BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def now_local() -> datetime:
    return datetime.now().replace(microsecond=0)


class BudgetScope(str, Enum):
    TOTAL = "total"
    PER_PERSON = "per_person"


class BudgetMode(str, Enum):
    """用户给定上限与系统估算分开保存，接受估算不会自动设置上限。"""

    KNOWN = "known"
    ESTIMATE = "estimate"


class SpendingStyle(str, Enum):
    """用于费用估算的消费标准，不代表酒店星级或已查询报价。"""

    ECONOMY = "economy"
    STANDARD = "standard"
    COMFORT = "comfort"


class Pace(str, Enum):
    RELAXED = "relaxed"
    BALANCED = "balanced"
    INTENSIVE = "intensive"


class ItemType(str, Enum):
    TRANSPORT = "transport"
    SIGHT = "sight"
    MEAL = "meal"
    HOTEL = "hotel"
    REST = "rest"
    TRANSFER = "transfer"


class FactType(str, Enum):
    TOOL_FACT = "tool_fact"          # 工具返回、可追溯到来源
    FIXTURE = "fixture"              # 离线演示固定数据，非真实结果
    USER_DOCUMENT = "user_document"  # 用户提供文档中的主张，未核验
    PUBLIC_DOCUMENT = "public_document"  # 已发布资料中的主张，非实时工具核验事实。
    PUBLIC_FACT = "public_fact"  # 人工审核发布且经日期/条件/时效检查的事实，非实时余量。
    MODEL_ESTIMATE = "model_estimate"  # 模型/规则估算
    UNVERIFIED = "unverified"        # 未能核验


class EvidenceStatus(str, Enum):
    OK = "ok"
    FAILED = "failed"
    UNKNOWN = "unknown"


class Severity(str, Enum):
    INFO = "info"
    WARNING = "warning"
    ERROR = "error"


class VersionStatus(str, Enum):
    DRAFT = "draft"
    ACCEPTED = "accepted"
    SUPERSEDED = "superseded"
    REJECTED = "rejected"


class ProposalStatus(str, Enum):
    PENDING = "pending"
    ACCEPTED = "accepted"
    CANCELLED = "cancelled"
    CONFLICT = "conflict"


class MemoryStatus(str, Enum):
    PENDING = "pending"
    CONFIRMED = "confirmed"
    REJECTED = "rejected"
    SUPERSEDED = "superseded"


class MemoryScope(str, Enum):
    """记忆的适用边界；来源旅行另由 trip_id 记录，二者不能混同。"""

    GLOBAL = "global"
    DESTINATION = "destination"
    TRIP = "trip"


class MemoryStrength(str, Enum):
    """明确限制须走确定性检查；普通偏好可以按相关性选取。"""

    PREFERENCE = "preference"
    CONSTRAINT = "constraint"


class MemoryConditions(BaseModel):
    """只保存能明确解释的旅行条件；未知条件不能默认视为满足。"""

    model_config = ConfigDict(extra="forbid")
    party: Literal["solo", "with_parents", "with_children", "family", "friends"] | None = None
    purpose: Literal["leisure", "business"] | None = None


class TripStage(str, Enum):
    COLLECTING = "collecting"
    AWAITING_REQUIREMENTS = "awaiting_requirements_confirmation"
    PLANNING = "planning"
    AWAITING_PLAN = "awaiting_plan_confirmation"
    ACCEPTED = "accepted"
    AWAITING_PROPOSAL = "awaiting_proposal_confirmation"
    FAILED = "failed"
    CANCELLED = "cancelled"


class GeoPoint(BaseModel):
    name: str = ""
    lat: float | None = None
    lon: float | None = None
    address: str = ""

    @property
    def has_coordinates(self) -> bool:
        return self.lat is not None and self.lon is not None


class TravelerGroup(BaseModel):
    adults: int = 1
    children: int = 0
    infants: int = 0
    note: str = ""

    @property
    def total(self) -> int:
        return max(0, self.adults + self.children + self.infants)

    @property
    def paying(self) -> int:
        """按票计费的乘客数（婴儿通常不计座，v1 按 1 名婴儿=0 计）。"""
        return max(1, self.adults + self.children)


class HotelInfo(BaseModel):
    booked: bool = False
    name: str = ""
    address: str = ""
    location: GeoPoint | None = None
    price_per_night: float | None = None
    total_price: float | None = None
    prepaid: bool = False
    note: str = ""

    def resolved_total(self, nights: int) -> float | None:
        if self.total_price is not None:
            return float(self.total_price)
        if self.price_per_night is not None:
            return float(self.price_per_night) * max(0, nights)
        return None


class PurchasedTicket(BaseModel):
    """已购票，不能与候选报价混同，金额只计一次。"""

    direction: Literal["outbound", "return"]
    mode: str = "flight"
    code: str = ""
    from_station: str = ""
    to_station: str = ""
    depart: datetime
    arrive: datetime
    price_total: float | None = None
    price_complete: bool = True
    note: str = ""


class MissingField(BaseModel):
    field: str
    label: str
    question: str
    severity: Literal["required", "recommended"] = "required"


class TripRequirements(BaseModel):
    model_config = ConfigDict(extra="ignore")
    # 仅由服务端演示设置注入，客户端不能请求以模拟房价代替真实报价。
    _offline_demo: bool = PrivateAttr(default=False)

    origin_city: str = ""
    destination_city: str = ""
    destination_region: str = ""
    destination_landmarks: list[str] = Field(default_factory=list)
    destination_details: dict[str, Any] = Field(default_factory=dict)
    start_date: date | None = None
    end_date: date | None = None
    duration_days: int | None = None
    earliest_departure: datetime | None = Field(default=None, description="去程首段班次最早发车／起飞时间")
    latest_return: datetime | None = Field(default=None, description="返程末段班次最晚到站／落地时间")
    travelers: TravelerGroup = Field(default_factory=TravelerGroup)
    budget: float | None = None
    budget_mode: BudgetMode = BudgetMode.ESTIMATE
    budget_scope: BudgetScope = BudgetScope.TOTAL
    spending_style: SpendingStyle = SpendingStyle.STANDARD
    accommodation_rooms: int | None = Field(default=None, ge=1, le=20)
    interests: list[str] = Field(default_factory=list)
    pace: Pace = Pace.RELAXED
    hotel: HotelInfo = Field(default_factory=HotelInfo)
    max_transfers: int | None = Field(default=None, ge=0)
    allowed_modes: list[str] = Field(default_factory=lambda: ["flight", "train"])
    hubs: list[str] = Field(default_factory=list)
    purchased: list[PurchasedTicket] = Field(default_factory=list)
    notes: str = ""
    additional_requirements: str = ""
    local_transport_preference: Literal["balanced","public","taxi","walk"] = "balanced"
    # 家庭/出发参考点：未提供时只能用明确标注的城市参考点估算，不能伪装成精确到家时间。
    home_location: GeoPoint | None = None
    # 只保存本次明确提供的场景，人数不能自动等同于亲子、家庭或带父母。
    travel_context: MemoryConditions = Field(default_factory=MemoryConditions)
    # 记录本次显式偏好，区别于 pace 等字段的程序默认值；不回写长期记忆。
    preference_overrides: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def resolve_budget_mode(cls, value):
        """兼容旧 JSON：有金额按上限规划；显式估算模式清除旧上限，不新增数据库列。"""
        if isinstance(value, dict):
            value = dict(value)
            if "budget_mode" not in value:
                value["budget_mode"] = "known" if value.get("budget") is not None else "estimate"
            if value.get("budget_mode") == "estimate":
                value["budget"] = None
        return value

    @property
    def days(self) -> int:
        if self.start_date and self.end_date:
            return (self.end_date - self.start_date).days + 1
        return int(self.duration_days or 0)

    @property
    def nights(self) -> int:
        return max(0, self.days - 1)

    @property
    def group_size(self) -> int:
        return self.travelers.total

    def budget_limit_group(self) -> float | None:
        if self.budget_mode == BudgetMode.ESTIMATE or self.budget is None:
            return None
        if self.budget_scope == BudgetScope.PER_PERSON:
            return float(self.budget) * max(1, self.group_size)
        return float(self.budget)

    def required_missing(self) -> list[MissingField]:
        missing: list[MissingField] = []
        if not self.origin_city.strip():
            missing.append(
                MissingField(
                    field="origin_city",
                    label="出发地",
                    question="这次从哪里出发？",
                )
            )
        if not self.destination_city.strip() and not self.destination_region:
            missing.append(
                MissingField(field="destination_city", label="目的地", question="这次想去哪里？城市、景点或旅行区域都可以。")
            )
        from app.domain.destination import is_region
        if is_region(self.destination_city or self.destination_region) and not self.destination_landmarks:
            missing.append(MissingField(field="destination_scope",label="旅行方向",
                question=f"去{self.destination_city or self.destination_region}还没确定地点也可以。更想看自然风景、体验城市美食，还是看人文古迹？我会结合天数推荐路线。"))
        if not self.start_date or not self.end_date:
            if self.duration_days:
                question = f"请给出具体出发日期（计划玩 {self.duration_days} 天，返程日期会据此推算）。"
            else:
                question = "请给出具体出发日期和返程日期（例如 2026-11-06 至 2026-11-08）。"
            missing.append(
                MissingField(
                    field="start_date/end_date",
                    label="旅行日期",
                    question=question,
                )
            )
        if not self.earliest_departure:
            missing.append(
                MissingField(
                    field="earliest_departure",
                    label="最早可出发时间",
                    question="去程首段列车或航班最早可以几点出发？",
                )
            )
        if not self.latest_return:
            missing.append(
                MissingField(
                    field="latest_return",
                    label="最晚返回时间（到站／落地）",
                    question="返程末段列车或航班最晚几点可以到站／落地？",
                )
            )
        if self.travelers.total < 1:
            missing.append(
                MissingField(
                    field="travelers",
                    label="乘客构成",
                    question="一共几位乘客？有儿童或婴儿吗？",
                )
            )
        if self.budget_mode == BudgetMode.KNOWN and (self.budget is None or self.budget <= 0):
            missing.append(
                MissingField(
                    field="budget",
                    label="预算",
                    question="这次旅行的预算多少？是两人/全员总额，还是人均？",
                )
            )
        if self.hotel.booked:
            if not self.hotel.name.strip():
                missing.append(
                    MissingField(
                        field="hotel.name",
                        label="已订酒店名称",
                        question="已订好的酒店叫什么？",
                    )
                )
            if not (self.hotel.location and self.hotel.location.has_coordinates) and not self.hotel.address.strip():
                missing.append(
                    MissingField(
                        field="hotel.location",
                        label="酒店位置",
                        question="酒店的具体地址或大致位置是哪里？用于估算第一天到达酒店的时间。",
                    )
                )
        return missing

    def recommended_missing(self) -> list[MissingField]:
        recommended: list[MissingField] = []
        if not self.interests:
            recommended.append(
                MissingField(
                    field="interests",
                    label="兴趣偏好",
                    question="有什么偏好？例如自然景观、博物馆、美食。",
                    severity="recommended",
                )
            )
        if self.hotel.booked and self.hotel.resolved_total(self.nights) is None:
            recommended.append(
                MissingField(
                    field="hotel.total_price",
                    label="酒店费用",
                    question="已订酒店的费用是多少？不知道也可以，但总预算会标记为不完整。",
                    severity="recommended",
                )
            )
        return recommended


class Evidence(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ev"))
    trip_id: str = ""
    kind: str = "unknown"
    title: str = ""
    summary: str = ""
    status: EvidenceStatus = EvidenceStatus.OK
    fact_type: FactType = FactType.UNVERIFIED
    source_name: str = ""
    source_url: str | None = None
    retrieved_at: datetime = Field(default_factory=now_local)
    applicable_date: date | None = None
    valid_until: datetime | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    citation: str | None = None
    query: str = ""
    failure_code: str | None = None
    failure_message: str | None = None
    stale: bool = False

    @property
    def usable(self) -> bool:
        return self.status == EvidenceStatus.OK


class WeatherDay(BaseModel):
    date: date
    condition: str = "未知"
    temp_high: float | None = None
    temp_low: float | None = None
    wind: str = ""
    source_name: str = ""
    fact_type: FactType = FactType.UNVERIFIED
    note: str = ""


class PoiInfo(BaseModel):
    id: str = ""
    provider: str = ""
    adcode: str = ""
    public_place_id: str | None = None
    public_days: dict[str, dict[str, Any]] = Field(default_factory=dict)
    name: str
    category: str = ""
    indoor: bool | None = None
    location: GeoPoint | None = None
    ticket_price: float | None = None
    open_time: str = ""
    close_time: str = ""
    closed_weekdays: list[int] = Field(default_factory=list)
    suggested_minutes: int = 120
    reservation: str = "unknown"  # required | not_required | unknown
    reservation_note: str = ""
    rating: float | None = None
    source_name: str = ""
    fact_type: FactType = FactType.UNVERIFIED
    evidence_id: str = ""


class RouteLeg(BaseModel):
    from_name: str
    to_name: str
    mode: str = "taxi"
    minutes: int
    distance_km: float | None = None
    cost_estimate: float | None = None
    fact_type: FactType = FactType.MODEL_ESTIMATE
    evidence_id: str = ""
    instructions: list[str] = Field(default_factory=list)
    alternatives: list[dict[str, Any]] = Field(default_factory=list)


class HotelQuote(BaseModel):
    """服务端酒店报价契约：金额为全组、全部房间、全部住宿晚数的人民币总额。"""
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    quote_id: str = Field(min_length=1)
    hotel_name: str = Field(min_length=1)
    city: str
    check_in: date
    check_out: date
    rooms: int = Field(ge=1)
    travelers: TravelerGroup
    spending_style: SpendingStyle
    room_type: str = Field(min_length=1)
    total_price: float = Field(ge=0)
    currency: Literal["CNY"]
    price_complete: bool = False
    available: bool | None = False
    price_basis: Literal["supplier_total", "search_price"] = "supplier_total"
    nightly_price: float | None = Field(default=None, gt=0)
    location: GeoPoint
    source_name: str = Field(min_length=1)
    source_url: str = ""
    retrieved_at: datetime
    valid_until: datetime

    @model_validator(mode="after")
    def consistent_search_price(self):
        if self.price_basis == "search_price":
            from decimal import Decimal
            nights = (self.check_out - self.check_in).days
            if self.nightly_price is None or nights <= 0 or self.available is not None:
                raise ValueError('搜索价核算需要每间每晚价格、有效住宿晚数；库存保持未知')
            total = (Decimal(str(self.nightly_price)) * self.rooms * nights).quantize(Decimal('0.01'))
            if total != Decimal(str(self.total_price)):
                raise ValueError('搜索价总额必须等于每间每晚价格乘以房间数和住宿晚数')
        return self

    @field_validator('location')
    @classmethod
    def valid_quote_location(cls, value):
        from math import isfinite
        if not value.has_coordinates or not (isfinite(value.lat) and isfinite(value.lon)
                and -90 <= value.lat <= 90 and -180 <= value.lon <= 180):
            raise ValueError('酒店报价必须包含有效坐标')
        return value

    @field_validator('retrieved_at', 'valid_until')
    @classmethod
    def local_quote_time(cls, value):
        return value.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None) if value.tzinfo else value


class ItineraryItem(BaseModel):
    id: str = Field(default_factory=lambda: new_id("it"))
    type: ItemType
    title: str
    start: datetime
    end: datetime
    location: GeoPoint | None = None
    cost: float = 0.0
    cost_note: str = ""
    evidence_ids: list[str] = Field(default_factory=list)
    fact_type: FactType = FactType.MODEL_ESTIMATE
    locked: bool = False
    # 由工作流按交通/住宿事实插入的固定条目；模型不能改写，局部修复可直接替换。
    system: bool = False
    route_key: str = ""
    schedule_anchor: datetime | None = None
    notes: str = ""
    hotel_quote: HotelQuote | None = None

    @model_validator(mode="after")
    def _check_range(self) -> "ItineraryItem":
        if self.end <= self.start:
            raise ValueError("行程条目结束时间必须晚于开始时间")
        return self

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


class DayPlan(BaseModel):
    date: date
    day_index: int
    title: str = ""
    items: list[ItineraryItem] = Field(default_factory=list)
    alternatives: list[ItineraryItem] = Field(default_factory=list)
    window_start: datetime
    window_end: datetime
    notes: str = ""


class BudgetBreakdown(BaseModel):
    currency: str = "CNY"
    mode: BudgetMode = BudgetMode.KNOWN
    transport_outbound: float = 0.0
    transport_return: float = 0.0
    accommodation: float = 0.0
    meals: float = 0.0
    tickets: float = 0.0
    local_transport: float = 0.0
    other: float = 0.0
    total: float = 0.0
    limit: float | None = None
    limit_scope: BudgetScope = BudgetScope.TOTAL
    per_person_total: float = 0.0
    remaining: float | None = None
    complete: bool = True
    incomplete_reasons: list[str] = Field(default_factory=list)
    estimate_low: float | None = None
    estimate_high: float | None = None
    estimated_categories: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)

    def recompute(self, group_size: int) -> "BudgetBreakdown":
        self.total = round(
            self.transport_outbound
            + self.transport_return
            + self.accommodation
            + self.meals
            + self.tickets
            + self.local_transport
            + self.other,
            2,
        )
        self.remaining = round(self.limit - self.total, 2) if self.limit is not None else None
        self.per_person_total = round(self.total / max(1, group_size), 2)
        self.complete = not self.incomplete_reasons
        return self


class ValidationIssue(BaseModel):
    """一个可路由的核验问题。

    `owner` 决定返工走哪个模块，`evidence_state` 区分“已证实不满足”与“只是缺少
    证据”；两者不能混成同一个错误，否则会把未知当成违规、或把真实冲突当资料缺失。
    """

    code: str
    severity: Severity
    message: str
    day_index: int | None = None
    item_id: str | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    fixable: bool = False
    suggestion: str = ""
    source: Literal["rule", "agent"] = "rule"
    category: Literal[
        "time", "price", "budget", "evidence", "content", "sequence", "constraint"
    ] = "content"
    owner: Literal["transport", "research", "planner", "user", "validator"] = "planner"
    # proven=已由证据或算术证实；missing=缺少可用证据；unknown=工具未能确认。
    evidence_state: Literal["proven", "missing", "unknown"] = "proven"
    requires_user_decision: bool = False


class ItineraryVersion(BaseModel):
    id: str = Field(default_factory=lambda: new_id("ver"))
    trip_id: str = ""
    version_number: int = 1
    status: VersionStatus = VersionStatus.DRAFT
    days: list[DayPlan] = Field(default_factory=list)
    budget: BudgetBreakdown = Field(default_factory=BudgetBreakdown)
    summary: str = ""
    created_at: datetime = Field(default_factory=now_local)
    base_version_id: str | None = None
    # 新建记录默认对应当前维护的提示词；已存记录中的显式版本号保持原值。
    prompt_version: str = "v2"
    generation_mode: str = "llm"  # llm | offline_rule
    issues: list[ValidationIssue] = Field(default_factory=list)
    locked_item_ids: list[str] = Field(default_factory=list)
    revision_scope: list[int] = Field(default_factory=list)
    # 生成该版本时实际采用的条件快照：区分"当前条件"与"方案采用的条件"。
    requirements_snapshot: dict[str, Any] = Field(default_factory=dict)
    # 使用同一业务库的证据指纹，正式提交在写锁内复核；不保存第二份报价正文。
    transport_snapshot: dict[str, Any] = Field(default_factory=dict)


class FieldChange(BaseModel):
    field: str
    label: str
    before: Any = None
    after: Any = None


class ChangedItem(BaseModel):
    kind: Literal["added", "removed", "modified"]
    item_type: str
    title: str
    before: dict[str, Any] | None = None
    after: dict[str, Any] | None = None
    field_changes: list[FieldChange] = Field(default_factory=list)
    time_delta_minutes: int = 0
    cost_delta: float = 0.0
    evidence_ids: list[str] = Field(default_factory=list)


class DayDiff(BaseModel):
    date: date
    day_index: int
    changed: bool = False
    items: list[ChangedItem] = Field(default_factory=list)
    cost_before: float = 0.0
    cost_after: float = 0.0
    cost_delta: float = 0.0
    time_before_minutes: int = 0
    time_after_minutes: int = 0


class ChangeSummary(BaseModel):
    days: list[DayDiff] = Field(default_factory=list)
    unchanged_day_indexes: list[int] = Field(default_factory=list)
    cost_before: float = 0.0
    cost_after: float = 0.0
    cost_delta: float = 0.0
    time_delta_minutes: int = 0
    added_count: int = 0
    removed_count: int = 0
    modified_count: int = 0
    scope_day_indexes: list[int] = Field(default_factory=list)


class ChangeProposal(BaseModel):
    id: str = Field(default_factory=lambda: new_id("prop"))
    trip_id: str = ""
    base_version_id: str
    base_version_number: int
    scope_day_indexes: list[int] = Field(default_factory=list)
    instruction: str = ""
    days: list[DayPlan] = Field(default_factory=list)
    diff: ChangeSummary = Field(default_factory=ChangeSummary)
    budget: BudgetBreakdown = Field(default_factory=BudgetBreakdown)
    status: ProposalStatus = ProposalStatus.PENDING
    issues: list[ValidationIssue] = Field(default_factory=list)
    summary: str = ""
    created_at: datetime = Field(default_factory=now_local)
    # 修改提案记录生成时的提示词版本，便于与对应运行记录核对。
    prompt_version: str = "v2"
    generation_mode: str = "llm"
    transport_snapshot: dict[str, Any] = Field(default_factory=dict)
    requirements_snapshot: dict[str, Any] = Field(default_factory=dict)
    collaboration_session_id: str | None = None

    def to_full_itinerary(self, base: ItineraryVersion) -> list[DayPlan]:
        by_index = {d.day_index: d for d in self.days}
        return [by_index.get(d.day_index, d) for d in base.days]


class PreferenceMemory(BaseModel):
    """一条可独立管理的长期偏好；模型建议在用户确认前始终是 pending。"""

    id: str = Field(default_factory=lambda: new_id("mem"))
    # 当前产品仅有本地单用户工作区；owner_id 由服务端设置，HTTP 请求不能指定。
    owner_id: str = "local_user"
    key: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    value: str = Field(min_length=1, max_length=500)
    status: MemoryStatus = MemoryStatus.PENDING
    # subject / scope / conditions 均参与适用性判断，不能只依靠文本相似度。
    subject: str = "self"
    scope: MemoryScope = MemoryScope.GLOBAL
    scope_value: str = ""
    conditions: MemoryConditions = Field(default_factory=MemoryConditions)
    strength: MemoryStrength = MemoryStrength.PREFERENCE
    source_kind: Literal["agent_suggestion", "user_direct", "user_edit", "legacy"] = "agent_suggestion"
    source_text: str = ""
    source_run_id: str | None = None
    # trip_id 表示偏好从哪次旅行得知，不代表只适用于该旅行。
    trip_id: str | None = None
    version: int = Field(default=1, ge=1)
    # ID 是稳定的逻辑记忆标识；编辑生成新版本并指向被替代的旧内容版本。
    supersedes_version: int | None = Field(default=None, ge=1)
    expires_at: datetime | None = None
    created_at: datetime = Field(default_factory=now_local)
    updated_at: datetime = Field(default_factory=now_local)
    confirmed_at: datetime | None = None

    @field_validator("expires_at")
    @classmethod
    def normalize_expiry(cls, value: datetime | None) -> datetime | None:
        """外部带时区的到期时间统一成项目使用的北京时间朴素时间。"""
        if value and value.tzinfo is not None:
            return value.astimezone(timezone(timedelta(hours=8))).replace(tzinfo=None)
        return value

    @model_validator(mode="after")
    def validate_scope(self) -> "PreferenceMemory":
        """按适用范围检查目标字段，阻止“限定条件丢失后变成全局偏好”。"""
        if self.scope == MemoryScope.GLOBAL and self.scope_value:
            raise ValueError("全局记忆不能设置 scope_value")
        if self.scope != MemoryScope.GLOBAL and not self.scope_value.strip():
            raise ValueError("限定范围的记忆必须设置 scope_value")
        if not self.subject.strip():
            raise ValueError("记忆主体不能为空")
        return self


class MemoryRevision(BaseModel):
    """被用户编辑替代的内容快照，保留当时状态、来源和明确的后继版本。"""

    record: PreferenceMemory
    status: Literal["superseded"] = "superseded"
    superseded_by_version: int = Field(ge=1)
    archived_at: datetime


class ReviewItem(BaseModel):
    text: str
    severity: Severity = Severity.INFO
    day_index: int | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    confidence: Literal["high", "medium", "low"] = "medium"


class GuideReview(BaseModel):
    document_id: str
    trip_id: str
    summary: str = ""
    keeps: list[ReviewItem] = Field(default_factory=list)
    problems: list[ReviewItem] = Field(default_factory=list)
    to_verify: list[ReviewItem] = Field(default_factory=list)
    suggestions: list[ReviewItem] = Field(default_factory=list)
    citations: list[str] = Field(default_factory=list)
    stale_warning: str | None = None
    mode: str = "offline_rule"
    retrieval: dict[str, Any] = Field(default_factory=dict)
    generated_at: datetime = Field(default_factory=now_local)


class DoorStep(BaseModel):
    """门到门行程中的一段：接驳、进站缓冲、干线、出站、入住。

    选项、行程系统条目与核验输入都从同一份步骤生成，避免三处各自估算。
    """

    kind: Literal["access", "checkin", "main", "deboard", "transfer", "hotel"]
    label: str
    start: datetime
    end: datetime
    mode: str = ""
    fact_type: FactType = FactType.MODEL_ESTIMATE
    evidence_id: str = ""
    cost: float = 0.0
    note: str = ""

    @property
    def minutes(self) -> int:
        return int((self.end - self.start).total_seconds() // 60)


class TransportOffer(BaseModel):
    id: str = Field(default_factory=lambda: new_id("off"))
    direction: Literal["outbound", "return"] = "outbound"
    mode: str = "flight"  # flight | train | bus
    carrier: str = ""
    code: str = ""
    cabin: str = ""  # 舱位/席别
    tax_included: bool | None = None
    from_city: str = ""
    from_station: str = ""
    to_city: str = ""
    to_station: str = ""
    depart: datetime
    arrive: datetime
    price_per_person: float | None = None
    price_complete: bool = True
    currency: str = "CNY"
    seats_available: int | None = None
    refundable: bool | None = None
    baggage_included: bool | None = None
    source_name: str = ""
    source_url: str | None = None
    retrieved_at: datetime = Field(default_factory=now_local)
    fact_type: FactType = FactType.UNVERIFIED
    through_ticket: bool = False
    note: str = ""
    # 外部报价来源与时效独立于用户已购票；应用刷新时间不表示供应商保证锁价。
    quote_provider: str | None = None
    supplier_quote_id: str | None = None
    quote_request_id: str | None = None
    quote_contract: str | None = None
    quote_price_basis: Literal["adult", "unknown"] = "unknown"
    availability_status: Literal["available", "sold_out", "unknown"] = "unknown"
    refresh_after: datetime | None = None
    supplier_valid_until: datetime | None = None
    timezone: str = "Asia/Shanghai"

    @model_validator(mode="after")
    def _check_range(self) -> "TransportOffer":
        if self.arrive <= self.depart:
            raise ValueError("交通到达时间必须晚于出发时间")
        return self


class SurfaceConnector(BaseModel):
    """城市参考点与异地枢纽之间的已查接入，独立于干线报价及家庭接驳。"""
    requested_city: str
    via_city: str
    station: str
    side: Literal['origin','destination']
    point: GeoPoint
    leg: RouteLeg
    offer_ids: list[str] = Field(default_factory=list)
    evidence_id: str = ''
    source_url: str = ''
    retrieved_at: datetime
    refresh_after: datetime


class TransportOption(BaseModel):
    id: str = Field(default_factory=lambda: new_id("opt"))
    search_version: str = ''
    direction: Literal["outbound", "return"] = "outbound"
    segments: list[TransportOffer] = Field(default_factory=list)
    group_price: float | None = None
    price_is_estimate: bool = True
    price_complete: bool = True
    # 票面价、全价、未知分开：只有 complete 能声称可按此价购买；fare_only 是已知票价
    # 但附加费用未确认，可进入估算规划，不能宣称严格满足预算。
    price_status: Literal["complete", "fare_only", "unknown"] = "complete"
    bookable: bool = True
    availability_status: Literal["available", "sold_out", "unknown"] = "unknown"
    availability_note: str = ""
    origin_connector: SurfaceConnector | None = None
    destination_connector: SurfaceConnector | None = None
    total_minutes: int = 0
    transfers: int = 0
    leave_home: datetime | None = None
    arrive_hotel: datetime | None = None
    leave_hotel: datetime | None = None
    arrive_home: datetime | None = None
    # 统一的门到门步骤与待核验项；planner 只消费这里，不再自行加固定缓冲。
    door_to_door: list[DoorStep] = Field(default_factory=list)
    verification_pending: list[dict[str, Any]] = Field(default_factory=list)
    home_arrival_estimated: bool = False
    hotel_checkin_confirmed: bool = True
    time_feasible: bool = True
    # 每个排除原因都带类别，用于区分时间、票价、余票与预算，而不是合并成一句话。
    blocking: list[dict[str, str]] = Field(default_factory=list)
    feasible: bool = True
    rejection_reasons: list[str] = Field(default_factory=list)
    tags: list[str] = Field(default_factory=list)
    evidence_id: str = ""
    fixture: bool = False
    note: str = ""

    @computed_field
    @property
    def route_type(self) -> str:
        modes = {segment.mode for segment in self.segments}
        if modes == {'train'}:
            return 'train_direct' if len(self.segments)==1 else 'train_transfer'
        if modes == {'flight'}:
            return 'flight_direct' if len(self.segments)==1 else 'flight_transfer'
        return 'air_rail' if modes == {'flight','train'} else 'other'

    @computed_field
    @property
    def departure_time(self) -> datetime | None:
        return self.segments[0].depart if self.segments else None

    @computed_field
    @property
    def arrival_time(self) -> datetime | None:
        if not self.segments:
            return None
        if self.destination_connector:
            from app.domain.door_to_door import deboard_minutes
            return self.segments[-1].arrive + timedelta(minutes=deboard_minutes(self.segments[-1].mode)+self.destination_connector.leg.minutes)
        return self.segments[-1].arrive

    @computed_field
    @property
    def city_departure_time(self) -> datetime | None:
        if not self.segments:return None
        if self.origin_connector:
            from app.domain.door_to_door import checkin_minutes
            return self.segments[0].depart-timedelta(minutes=checkin_minutes(self.segments[0].mode)+self.origin_connector.leg.minutes)
        return self.segments[0].depart

    @computed_field
    @property
    def intercity_minutes(self) -> int:
        if not self.segments:
            return 0
        return int((self.arrival_time - self.city_departure_time).total_seconds() // 60)

    @property
    def label(self) -> str:
        if not self.segments:
            return "未知方案"
        first, last = self.segments[0], self.segments[-1]
        modes = "+".join(s.mode for s in self.segments)
        origin = self.origin_connector.requested_city if self.origin_connector else first.from_city
        destination = self.destination_connector.requested_city if self.destination_connector else last.to_city
        return f"{origin}→{destination} {modes} {first.depart:%m-%d %H:%M}→{last.arrive:%m-%d %H:%M}"

    def has_gap(self, code: str) -> bool:
        return any(item.get("code") == code for item in self.verification_pending)


class TransportPlan(BaseModel):
    direction: Literal["outbound", "return"]
    options: list[TransportOption] = Field(default_factory=list)
    # 参与往返组合与预算比较的计算池；展示数量只作用于 options，不能缩小计算范围。
    candidates: list[TransportOption] = Field(default_factory=list)
    rejected: list[TransportOption] = Field(default_factory=list)
    recommended_id: str | None = None
    provider_mode: str = "fixture"
    fixture: bool = False
    queries: list[str] = Field(default_factory=list)
    failures: list[dict[str, str]] = Field(default_factory=list)
    note: str = ""
    audit: dict[str, Any] = Field(default_factory=dict)
    coverage: list[dict[str, Any]] = Field(default_factory=list)

    @property
    def recommended(self) -> TransportOption | None:
        for option in self.options:
            if option.id == self.recommended_id:
                return option
        return self.options[0] if self.options else None

    @property
    def pool(self) -> list[TransportOption]:
        """计算池；旧检查点没有 candidates 时退回展示候选。"""
        return self.candidates or self.options


class TransportQueryResult(BaseModel):
    """外部渠道分别保留成功/空/失败，单个渠道失败不能吞掉其他渠道的有效候选。"""

    offers: list[TransportOffer] = Field(default_factory=list)
    failures: list[dict[str, str]] = Field(default_factory=list)
    status: Literal["ok", "empty", "partial", "failed"] = "ok"
    warnings: list[str] = Field(default_factory=list)
    location_lookups: list[dict[str, Any]] = Field(default_factory=list)
    rail_location_lookups: list[dict[str, Any]] = Field(default_factory=list)
    coverage: list[dict[str, Any]] = Field(default_factory=list)
    surface_connectors: list[SurfaceConnector] = Field(default_factory=list)


class TransportSelection(BaseModel):
    outbound_id: str
    return_id: str
    selection_mode: str = "auto_recommended"  # auto_recommended | user | purchased
    note: str = ""


class TransportFilters(BaseModel):
    """交通筛选条件；可以来自需求字段，也可以来自已确认的长期限制。

    放在领域层是因为它同时被"记忆解释器"和"交通工具"使用；两边都只依赖这个结构，
    不互相导入，避免 memory 与 tools 之间出现环形依赖。
    """

    avoid_night: bool = False
    # 空列表表示所有交通方式；不坐“夜间航班”只作用于 flight，避免误排夜间火车。
    night_modes: list[str] = Field(default_factory=list)
    max_transfers: int | None = None
    # None 是未限制，[] 是多条限制取交集后无解，两者不能混用。
    allowed_modes: list[str] | None = None
    excluded_modes: list[str] = Field(default_factory=list)

    def active(self) -> bool:
        return self.avoid_night or self.max_transfers is not None or self.allowed_modes is not None or bool(self.excluded_modes)


class Trip(BaseModel):
    id: str = Field(default_factory=lambda: new_id("trip"))
    owner_id: str = "local_user"  # 服务端 Actor 写入；创建请求不接受此字段。
    title: str = "未命名旅行"
    stage: TripStage = TripStage.COLLECTING
    requirements: TripRequirements = Field(default_factory=TripRequirements)
    requirements_confirmed: bool = False
    accepted_version_id: str | None = None
    pending_action: dict[str, Any] | None = None
    last_run_id: str | None = None
    offline_mode: bool = False
    created_at: datetime = Field(default_factory=now_local)
    updated_at: datetime = Field(default_factory=now_local)
    last_error: str | None = None


class RunEvent(BaseModel):
    id: int | None = None
    run_id: str
    trip_id: str
    seq: int = 0
    agent: str = "system"
    event_type: str = "log"
    status: str = "ok"
    summary: str = ""
    payload: dict[str, Any] = Field(default_factory=dict)
    duration_ms: int | None = None
    created_at: datetime = Field(default_factory=now_local)


class RunStats(BaseModel):
    run_id: str
    model_calls: int = 0
    tool_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    duration_ms: int | None = None
    status: str = "running"


class DocumentRecord(BaseModel):
    id: str = Field(default_factory=lambda: new_id("doc"))
    trip_id: str
    title: str
    kind: str = "guide"
    source: str = "paste"
    source_url: str | None = None
    content: str
    published_at: date | None = None
    created_at: datetime = Field(default_factory=now_local)
    chunk_count: int = 0
    version: int = 1
    visibility: str = "private"
    index_status: str = "pending"


class RetrievedChunk(BaseModel):
    chunk_id: str
    document_id: str
    document_version: int = 1
    source_url: str | None = None
    visibility: str = "private"
    channels: list[str] = Field(default_factory=list)
    ranks: dict[str, int] = Field(default_factory=dict)
    title: str
    ordinal: int
    text: str
    char_start: int
    char_end: int
    page: int | None = None
    score: float = 0.0
    citation: str = ""
    published_at: date | None = None
    stale: bool = False


class PendingAction(BaseModel):
    type: str
    title: str
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)


DEEP_MERGE_SKIP = {None}


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """递归合并部分更新；None 表示“未提供”，不覆盖已有值。"""
    result = dict(base)
    for key, value in patch.items():
        if value is None:
            continue
        if isinstance(value, dict) and isinstance(result.get(key), dict):
            result[key] = deep_merge(result[key], value)
        else:
            result[key] = value
    return result
