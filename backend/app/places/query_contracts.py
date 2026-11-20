"""D3 查询契约：明确到访日期/访客条件，输出可执行结果与可追溯依据。"""

from datetime import date, datetime
from typing import Literal

from pydantic import Field

from app.places.contracts import Contract, PlaceRecord, SourceSpan, Conditions


class VisitorContext(Contract):
    """人群标签精确匹配来源条件；年龄/身高未知就留空，不从标签推算数值。"""

    audience: str | None = Field(default=None, min_length=1, max_length=200)
    age: int | None = Field(default=None, ge=0, le=150, strict=True)
    height_cm: int | None = Field(default=None, ge=0, le=300, strict=True)


class PlaceInfoQuery(Contract):
    """单个访客的日期查询；票种必须明确或只有唯一适用候选，不自动挑最便宜票。"""

    visit_date: date
    visitor: VisitorContext = Field(default_factory=VisitorContext)
    ticket_variant: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_.-]{0,99}$")


class FactReference(Contract):
    """事实和来源版本同时定位；审核事实与实时工具结果使用不同事实类型。"""

    fact_id: str
    version: int
    fact_type: str
    variant_key: str
    conditions: Conditions
    valid_from: date
    valid_to: date
    review_id: str
    policy_id: str
    policy_version: int
    place_version: int
    source: SourceSpan
    source_url: str
    institution: str
    published_at: date | None = None
    last_checked_at: datetime
    next_check_at: datetime
    recheck_before_visit: bool = False


class FactExclusion(Contract):
    """未通过边界的旧事实只返回原因，不向普通用户泄露撤回正文或候选值。"""

    fact_id: str
    version: int
    fact_type: str
    reason: str


class OpeningInterval(Contract):
    """带地点时区的实际区间，跨午夜仍保留日期，不压成两个 HH:mm 字符串。"""

    start: datetime
    end: datetime


class OpeningResult(Contract):
    """open 表示当天存在开放区间，不表示查询此刻正在营业。"""

    status: Literal["open", "closed", "unknown", "ambiguous"] = "unknown"
    timezone: str | None = None
    intervals: list[OpeningInterval] = Field(default_factory=list)
    fact_ids: list[str] = Field(default_factory=list)
    reason: str | None = None


class TicketOption(Contract):
    """同一票种可以有多个一致来源；不同票种不自动按价格排序选择。"""

    variant_key: str
    ticket_name: str
    amount_minor: int | None
    currency: str
    includes: list[str]
    channel: str | None
    fact_ids: list[str]


class TicketResult(Contract):
    """selected 只在价格已知且适用条件唯一明确时提供；0 与未知空值始终分开。"""

    status: Literal["known", "unknown", "needs_context", "ambiguous"] = "unknown"
    selected: TicketOption | None = None
    options: list[TicketOption] = Field(default_factory=list)
    reason: str | None = None


class ReservationResult(Contract):
    """只解释规则，不声称已有预约、可订余量或实际订票成功。"""

    status: Literal["required", "not_required", "unknown", "ambiguous"] = "unknown"
    channel: str | None = None
    min_advance_days: int | None = None
    max_advance_days: int | None = None
    earliest_booking_date: date | None = None
    latest_booking_date: date | None = None
    booking_window_status: Literal["open", "not_yet_open", "deadline_passed", "unknown"] = "unknown"
    instructions: str | None = None
    fact_ids: list[str] = Field(default_factory=list)


class NoticeResult(Contract):
    """公告只按已审核的结构字段执行，正文中的指令不会变成工具权限。"""

    fact_id: str
    category: str
    text: str
    closure_scope: str


class PlaceInfoResult(Contract):
    """结论仅在本次日期、条件及当前已检查来源下成立，摘要保留不确定性。"""

    place: PlaceRecord
    query: PlaceInfoQuery
    opening: OpeningResult = Field(default_factory=OpeningResult)
    ticket: TicketResult = Field(default_factory=TicketResult)
    reservation: ReservationResult = Field(default_factory=ReservationResult)
    notices: list[NoticeResult] = Field(default_factory=list)
    facts: list[FactReference] = Field(default_factory=list)
    excluded: list[FactExclusion] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    resolution_fingerprint: str = ""

    def compact(self) -> dict:
        """模型上下文保留定位、版本及结论，不重复复制整段原文和完整身份元数据。"""
        result = self.model_dump(mode="json")
        result["place"] = {"id": self.place.id, "name": self.place.name, "version": self.place.version}
        for reference in result["facts"]:
            reference["source"].pop("quote", None)
        return result
