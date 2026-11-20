"""D1 类型契约：金额为整数分，日期区间包含两端，原文引用为 [start,end)。"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Contract(BaseModel):
    """拒绝未知字段；数值业务字段另用 strict 避免布尔值或小数被当整数分。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ProviderIdentity(Contract):
    """平台命名空间内的外部 ID；不同平台同名 ID 不代表同一景点。"""

    provider: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    external_id: str = Field(min_length=1, max_length=200)


class Coordinates(Contract):
    """坐标必须连同坐标系保存，禁止把 GCJ-02 数值直接解释为 WGS84。"""

    latitude: float = Field(ge=-90, le=90, allow_inf_nan=False)
    longitude: float = Field(ge=-180, le=180, allow_inf_nan=False)
    coordinate_system: Literal["WGS84", "GCJ02", "BD09"]


class PlaceInput(Contract):
    """行政区划码作为精确城市标识；同名、同城均不是自动去重依据。"""

    name: str = Field(min_length=1, max_length=200)
    aliases: list[str] = Field(default_factory=list, max_length=30)
    city_code: str = Field(pattern=r"^[0-9]{6}$", description="六位城市行政区划码")
    district: str | None = Field(default=None, min_length=1, max_length=100)
    address: str | None = Field(default=None, min_length=1, max_length=500)
    coordinates: Coordinates | None = None
    provider_ids: list[ProviderIdentity] = Field(default_factory=list, max_length=20)

    @field_validator("aliases")
    @classmethod
    def validate_aliases(cls, values: list[str]) -> list[str]:
        """别名只用于查找候选，去重空白后保存，不赋予合并景点的权力。"""
        normalized = [value.strip() for value in values]
        if any(not value or len(value) > 200 for value in normalized):
            raise ValueError("别名必须为 1–200 字符")
        return list(dict.fromkeys(normalized))

    @model_validator(mode="after")
    def unique_providers(self):
        """单景点的同一个平台只接受一个主 ID，入口或子景点需另建景点。"""
        providers = [item.provider for item in self.provider_ids]
        if len(set(providers)) != len(providers):
            raise ValueError("同一平台不能重复绑定 ID")
        return self


class PlaceUpdate(PlaceInput):
    """身份修改使用完整替换和乐观锁；省略字段表示清空对应可选元数据。"""

    expected_version: int = Field(ge=1, strict=True)


class PlaceRecord(PlaceInput):
    """景点当前身份；此记录本身不代表票价或营业时间已通过核验。"""

    id: str
    version: int
    created_at: datetime
    updated_at: datetime


class TimeSlot(Contract):
    """当地时间段，end_day_offset=1 明确表示跨午夜；最多持续一天。"""

    start: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    end_day_offset: int = Field(default=0, ge=0, le=1, strict=True)

    def bounds(self) -> tuple[int, int]:
        """转为从当天零点起的分钟，仅用于契约校验，不推断实际到访日安排。"""
        start = int(self.start[:2]) * 60 + int(self.start[3:])
        end = int(self.end[:2]) * 60 + int(self.end[3:]) + self.end_day_offset * 1440
        return start, end

    @model_validator(mode="after")
    def valid_interval(self):
        """结束必须晚于开始；显式跨日避免把错误输入悄悄理解为夜间开放。"""
        start, end = self.bounds()
        if not 0 < end - start <= 1440:
            raise ValueError("开放时段必须大于零且不超过一天")
        return self


class DaySchedule(Contract):
    """关闭状态与时段互斥；资料没有给出安排时不要构造空的开放规则。"""

    closed: bool = Field(default=False, strict=True)
    slots: list[TimeSlot] = Field(default_factory=list, max_length=12)

    @model_validator(mode="after")
    def validate_slots(self):
        """拒绝矛盾或重叠时段；相邻时间段允许保存。"""
        if self.closed == bool(self.slots):
            raise ValueError("闭馆规则不能带开放时段，开放规则至少包含一个时段")
        intervals = sorted(slot.bounds() for slot in self.slots)
        if any(left[1] > right[0] for left, right in zip(intervals, intervals[1:])):
            raise ValueError("同一天的开放时段不能重叠")
        return self


class WeeklySchedule(DaySchedule):
    """星期采用 ISO 1=周一、7=周日；未列出的星期表示未知。"""

    weekdays: list[Annotated[int, Field(ge=1, le=7, strict=True)]] = Field(min_length=1, max_length=7)


class DateSchedule(DaySchedule):
    """特殊日期安排独立于常规星期规则，后续日期解析时优先使用。"""

    date: date


class OpeningHours(Contract):
    """营业安排只保存原文支持的规则；临时公告使用独立 Notice 事实。"""

    fact_type: Literal["opening_hours"]
    timezone: str = Field(min_length=1, max_length=100)
    weekly: list[WeeklySchedule] = Field(default_factory=list, max_length=7)
    exceptions: list[DateSchedule] = Field(default_factory=list, max_length=366)

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        """验证 IANA 时区；采集时间的 UTC 不能代替景点本地营业时区。"""
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise ValueError("必须使用有效 IANA 时区") from exc
        return value

    @model_validator(mode="after")
    def unique_days(self):
        """同一周几或特殊日期只能有一份完整安排，冲突应拆为候选事实。"""
        days = [day for rule in self.weekly for day in rule.weekdays]
        dates = [rule.date for rule in self.exceptions]
        if not self.weekly and not self.exceptions:
            raise ValueError("至少提供星期规则或特殊日期安排")
        if len(set(days)) != len(days) or len(set(dates)) != len(dates):
            raise ValueError("星期或特殊日期重复")
        return self


class Conditions(Contract):
    """事实适用范围；年龄单位周岁、身高单位厘米，界限均包含端点。"""

    audience: str | None = Field(default=None, min_length=1, max_length=200)
    min_age: int | None = Field(default=None, ge=0, le=150, strict=True)
    max_age: int | None = Field(default=None, ge=0, le=150, strict=True)
    min_height_cm: int | None = Field(default=None, ge=0, le=300, strict=True)
    max_height_cm: int | None = Field(default=None, ge=0, le=300, strict=True)
    notes: str | None = Field(default=None, min_length=1, max_length=2000)

    @model_validator(mode="after")
    def valid_ranges(self):
        """未知限制保持空值，不擅自补成年龄或人群默认值。"""
        for lower, upper in ((self.min_age, self.max_age), (self.min_height_cm, self.max_height_cm)):
            if lower is not None and upper is not None and lower > upper:
                raise ValueError("适用范围下限不能大于上限")
        return self


class Ticket(Contract):
    """未知金额为 null，明确免费为 0；整数分不接受小数或布尔值。"""

    fact_type: Literal["ticket"]
    ticket_name: str = Field(min_length=1, max_length=200)
    amount_minor: int | None = Field(default=None, ge=0, strict=True)
    currency: Literal["CNY", "USD", "EUR", "GBP", "HKD", "MOP"] = Field(description="首版仅支持小数位为两位的这些币种，金额单位为分")
    includes: list[str] = Field(default_factory=list, max_length=30)
    channel: str | None = Field(default=None, min_length=1, max_length=300)

    @field_validator("includes")
    @classmethod
    def valid_includes(cls, values: list[str]) -> list[str]:
        """包含项目逐项校验，避免空项目或超长文本绕过契约。"""
        if any(not value.strip() or len(value.strip()) > 300 for value in values):
            raise ValueError("包含项目必须为 1–300 字符")
        return [value.strip() for value in values]


class Reservation(Contract):
    """预约要求可未知；提前天数明确是至少/最多，不把开放窗口当截止时间。"""

    fact_type: Literal["reservation"]
    required: bool | None = Field(default=None, strict=True)
    channel: str | None = Field(default=None, min_length=1, max_length=500)
    min_advance_days: int | None = Field(default=None, ge=0, le=366, strict=True)
    max_advance_days: int | None = Field(default=None, ge=0, le=366, strict=True)
    instructions: str = Field(min_length=1, max_length=4000)

    @model_validator(mode="after")
    def valid_advance(self):
        """预约提前范围必须自洽，实际可预约情况仍由后续实时工具确认。"""
        if self.min_advance_days is not None and self.max_advance_days is not None:
            if self.min_advance_days > self.max_advance_days:
                raise ValueError("最少提前天数不能超过最多提前天数")
        return self


class Notice(Contract):
    """公告保留说明和类型，适用人群与生效区间由事实外层统一表达。"""

    fact_type: Literal["notice"]
    text: str = Field(min_length=1, max_length=8000)
    category: Literal["closure", "restriction", "general"] = "general"
    closure_scope: Literal["whole_place", "partial", "unspecified"] = "unspecified"

    @model_validator(mode="after")
    def validate_closure_scope(self):
        """只有明确的整景点闭馆公告才能覆盖常规开放规则，不能把入口封闭误判成全闭馆。"""
        if self.category != "closure" and self.closure_scope != "unspecified":
            raise ValueError("非闭馆公告不能指定闭馆范围")
        return self


FactValue = Annotated[OpeningHours | Ticket | Reservation | Notice, Field(discriminator="fact_type")]


class SourceSpan(BaseModel):
    """quote 不做 strip，以保存后的来源正文逐字定位，不能用模型摘要充当依据。"""

    model_config = ConfigDict(extra="forbid")
    document_id: str = Field(min_length=1, max_length=100)
    version: int = Field(ge=1, strict=True)
    char_start: int = Field(ge=0, strict=True)
    char_end: int = Field(gt=0, strict=True)
    quote: str = Field(min_length=1, max_length=8000)

    @model_validator(mode="after")
    def valid_span(self):
        """原文区间必须非空且长度一致，是否真实对应正文由事务内检查。"""
        if not self.quote.strip() or self.char_end - self.char_start != len(self.quote):
            raise ValueError("原文区间和引文长度不一致或引文为空")
        return self


class FactInput(Contract):
    """D1 只创建候选；请求不能选择已发布状态、所有者或审核结论。"""

    variant_key: str = Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,99}$")
    value: FactValue
    conditions: Conditions = Field(default_factory=Conditions)
    valid_from: date | None = None
    valid_to: date | None = None
    source: SourceSpan

    @model_validator(mode="after")
    def valid_dates(self):
        """生效和结束日期包含端点；缺失表示来源未说明，而非永久有效。"""
        if self.valid_from and self.valid_to and self.valid_from > self.valid_to:
            raise ValueError("有效期开始不能晚于结束")
        if isinstance(self.value, OpeningHours):
            for exception in self.value.exceptions:
                if (self.valid_from and exception.date < self.valid_from) or (self.valid_to and exception.date > self.valid_to):
                    raise ValueError("特殊日期必须落在事实有效区间内")
        return self


class FactUpdate(FactInput):
    """候选编辑为追加不可变版本，不能覆盖历史来源。"""

    expected_version: int = Field(ge=1, strict=True)


class FactRecord(FactInput):
    """管理侧原始编辑记录未绑定到访条件；必须经过 D3 查询解析才能用于预算/开放检查。"""

    id: str
    place_id: str
    version: int
    active_version: int
    status: Literal["candidate"] = "candidate"
    publication_status: Literal["unreviewed", "published", "conflicted", "needs_review", "retracted", "superseded"] = "unreviewed"
    usable_for_planning: Literal[False] = False
    date_applicability: Literal["not_evaluated", "within_declared_range", "outside_declared_range", "unspecified"] = "not_evaluated"
    created_at: datetime
    created_by: str
