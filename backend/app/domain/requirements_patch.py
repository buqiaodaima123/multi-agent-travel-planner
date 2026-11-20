"""协调模型的部分更新契约：向模型说明字段，并阻止未知字段被静默忽略。"""

from __future__ import annotations

from datetime import date, datetime, time
from typing import Any, Literal, ClassVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.domain.models import BudgetMode, BudgetScope, Pace, PurchasedTicket, SpendingStyle


def _remove_omission_defaults(schema: dict[str, Any]) -> None:
    """省略占位值不属于合法输出，不能在发给模型的 Schema 中显示成 default:null。"""
    for field in schema.get("properties", {}).values():
        if field.get("default", "absent") is None:
            field.pop("default")


class PartialUpdate(BaseModel):
    """只更新实际提交的字段；嵌套对象也必须保留“未提及”与“显式零值”的区别。

    字段的 None 默认值表示“没有提交”；只有 clearable_fields 允许明确取消限制。
    to_patch 使用 exclude_unset 递归排除这些占位值，不能用 exclude_defaults，
    否则 false、0、空数组等明确修改可能被误删。模型不得用 null 清空用户已有需求。
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, allow_inf_nan=False,
                              json_schema_extra=_remove_omission_defaults)
    clearable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def reject_null(cls, data: Any) -> Any:
        """在校验入口拒绝显式清空；正常的省略字段不会出现在 data 中。"""
        if isinstance(data, dict) and any(value is None and key not in cls.clearable_fields for key,value in data.items()):
            raise ValueError("需求补丁未提及字段应省略，不能使用 null 清空")
        return data

    def to_patch(self) -> dict[str, Any]:
        """返回可交给既有深合并逻辑的 JSON 数据，不注入任何嵌套默认值。"""
        return self.model_dump(mode="json", exclude_unset=True)


class LocationPatch(PartialUpdate):
    """酒店坐标的部分更新；没有明确坐标时仅提交名称或地址。"""

    name: str = Field(default=None, min_length=1, description="用户明确提供的位置名称")
    lat: float = Field(default=None, ge=-90, le=90, description="已知纬度，不从常识编造")
    lon: float = Field(default=None, ge=-180, le=180, description="已知经度，不从常识编造")
    address: str = Field(default=None, min_length=1, description="用户明确提供的地址")


class TravelersPatch(PartialUpdate):
    """只提交被明确提到的乘客类别，不把未提及的成人数重置为默认一人。"""

    adults: int = Field(default=None, ge=0, description="成人数")
    children: int = Field(default=None, ge=0, description="儿童数")
    infants: int = Field(default=None, ge=0, description="婴儿数")
    note: str = Field(default=None, description="用户提供的乘客补充信息")


class HotelPatch(PartialUpdate):
    """已订酒店只由用户明确修改；房间费用已经是全组房间合计，不再乘人数。"""

    booked: bool = Field(default=None, description="用户是否明确表示已经订好酒店")
    name: str = Field(default=None, min_length=1, description="酒店名称")
    address: str = Field(default=None, min_length=1, description="酒店地址")
    location: LocationPatch = Field(default=None, description="已知的酒店位置，不补造坐标")
    price_per_night: float = Field(default=None, ge=0, description="全组全部房间每晚合计人民币金额")
    total_price: float = Field(default=None, ge=0, description="本次全组住宿人民币总额，不再乘人数或晚数")
    prepaid: bool = Field(default=None, description="用户是否明确表示已付款")
    note: str = Field(default=None, description="用户提供的住宿补充信息")


class TravelContextPatch(PartialUpdate):
    """只提交当前旅行明确的场景，长期条件与人数不构成推断依据。"""

    party: Literal["solo", "with_parents", "with_children", "family", "friends"] = Field(default=None)
    purpose: Literal["leisure", "business"] = Field(default=None)


class PurchasedTicketInput(PurchasedTicket):
    """新增或替换已购票列表时必须提供完整票记录，并拒绝误写的字段名。"""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class RequirementsPatch(PartialUpdate):
    """当前消息明确给出的需求字段；所有字段均可省略，嵌套对象深合并、列表整体替换。"""

    origin_city: str = Field(default=None, min_length=1, description="出发城市")
    home_location: LocationPatch = Field(default=None, description="家庭/出发位置，用于核对到家时间")
    destination_city: str = Field(default=None, min_length=1, description="目的地城市")
    destination_region: str = Field(default=None, description="用户明确提到的省份或旅行区域，不作为交通城市")
    destination_landmarks: list[str] = Field(default=None, description="用户明确想去的景点原名，含历史中已表达的目标，不能只保留省份而丢失景点")
    start_date: date = Field(default=None, description="明确的出发日期，YYYY-MM-DD")
    end_date: date = Field(default=None, description="明确的返程日期，YYYY-MM-DD")
    duration_days: int = Field(default=None, ge=1, description="旅行天数，不等于具体日期")
    earliest_departure: datetime | time = Field(default=None, description="去程首段最早发车/起飞")
    latest_return: datetime | time = Field(default=None, description="返程末段最晚到站/落地")
    travelers: TravelersPatch = Field(default=None, description="仅更新明确提及的乘客类别")
    budget: float = Field(default=None, ge=0, description="用户明确给出的人民币预算数值，口径另见 budget_scope")
    budget_mode: BudgetMode = Field(default=None, description="known 按用户金额上限规划；estimate 用户不知道预算或希望先估算，切换后清除旧上限")
    budget_scope: BudgetScope = Field(default=None, description="total 全组；per_person 人均，只按用户明确口径填写")
    spending_style: SpendingStyle = Field(default=None, description="费用估算标准：economy 经济、standard 适中、comfort 舒适；仅按用户表达填写")
    accommodation_rooms: int = Field(default=None, ge=1, le=20, description="全组需要的房间数，未说明时省略")
    interests: list[str] = Field(default=None, description="本次明确选择的兴趣，整体替换；空数组表示明确取消")
    pace: Pace = Field(default=None, description="本次明确选择的节奏")
    hotel: HotelPatch = Field(default=None, description="只合并明确给出的酒店字段")
    clearable_fields: ClassVar[frozenset[str]] = frozenset({'max_transfers'})
    max_transfers: int | None = Field(default=None, ge=0, description="0直达，null不限")
    allowed_modes: list[Literal["flight", "train", "bus"]] = Field(default=None, description="用户明确允许的交通方式，整体替换")
    hubs: list[str] = Field(default=None, description="用户明确允许的中转城市，整体替换")
    purchased: list[PurchasedTicketInput] = Field(default=None, description="已购票完整列表，整体替换，不能删除未被用户取消的原票")
    notes: str = Field(default=None, description="用户明确提供的旅行备注")
    additional_requirements: str = Field(default=None, description="本次其他明确要求")
    local_transport_preference: Literal["balanced","public","taxi","walk"] = Field(default=None,title="市内出行",description="出行偏好")
    travel_context: TravelContextPatch = Field(default=None, description="本次明确的同行场景与目的，按字段合并")
    preference_overrides: dict[str, str] = Field(default=None, description="本次其他明确偏好，键为记忆属性名；不从长期记忆复制")
