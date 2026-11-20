"""只读景点查询工具：Actor、旅行权限和访客条件由可信工厂绑定。"""

from collections.abc import Callable
from datetime import date, timedelta

from langchain_core.tools import tool
from pydantic import Field

from app.domain.models import TripRequirements
from app.errors import InputError
from app.places.query_contracts import PlaceInfoQuery, VisitorContext
from app.places.contracts import Contract
from app.retrieval.repository import KnowledgeRepository
from app.tools.registry import bind_tool


class PlaceToolInput(Contract):
    """工具参数只表达查询意图；拒绝任何额外权限或伪造访客条件字段。"""

    place_id: str = Field(min_length=1, max_length=100)
    visit_date: date
    ticket_variant: str | None = Field(default=None, pattern=r"^[a-z0-9][a-z0-9_.-]{0,99}$")


def create_place_info_tool(service, actor, *, trip_id=None,
                           requirements: Callable[[], TripRequirements] | None = None,
                           visitor: Callable[[], VisitorContext] | None = None, group: bool = False):
    """模型只能选择景点、日期和票种，不能伪造身份、年龄、身高、审核结论或来源时效。"""

    @tool("get_place_info", args_schema=PlaceToolInput)
    def get_place_info(place_id: str, visit_date: date, ticket_variant: str | None = None) -> dict:
        """查询指定到访日的已发布景点事实，返回开放区间、适用票价、预约规则及来源。"""
        if trip_id is not None:
            with service.db.connect() as conn:
                KnowledgeRepository.require_trip(conn, actor, trip_id)
        req = requirements() if requirements else None
        end = None
        if req:
            end = req.end_date or (req.start_date + timedelta(days=req.days - 1) if req.start_date and req.days > 0 else None)
        if req and ((req.start_date and visit_date < req.start_date) or (end and visit_date > end)):
            raise InputError("查询日期必须属于绑定旅行")
        if group:
            if req is None:
                raise InputError("全组景点查询必须绑定旅行需求")
            return service.group_info(actor, place_id, visit_date, req.travelers, ticket_variant)
        context = visitor() if visitor else VisitorContext()
        request = PlaceInfoQuery(visit_date=visit_date, visitor=context, ticket_variant=ticket_variant)
        return service.get_info(actor, place_id, request).compact()

    return bind_tool(get_place_info, trip_id) if trip_id else get_place_info
