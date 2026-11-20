"""景点身份查询与管理接口；D1 候选事实不暴露给普通用户或模型工具。"""

from datetime import date
from typing import Literal

from fastapi import APIRouter, Query, Request

from app.places.contracts import FactInput, FactUpdate, PlaceInput, PlaceUpdate
from app.retrieval.public_contracts import ReviewInput, PublishInput, RetractInput
from app.places.query_contracts import PlaceInfoQuery, VisitorContext
from app.errors import InputError

router = APIRouter(prefix="/api")


@router.get("/places")
def find_places(request: Request, city_code: str = Query(pattern=r"^[0-9]{6}$"),
                name: str | None = Query(default=None, min_length=1, max_length=200),
                provider: str | None = Query(default=None, pattern=r"^[a-z][a-z0-9_-]{0,39}$"),
                external_id: str | None = Query(default=None, min_length=1, max_length=200)):
    """返回身份候选而非唯一猜测；城市与外部平台 ID 均执行精确匹配。"""
    return request.app.state.places.find(request.state.actor, city_code=city_code, name=name,
                                         provider=provider, external_id=external_id)


@router.get("/places/{place_id}")
def get_place(request: Request, place_id: str, visit_date: date | None = None,
              ticket_variant: str | None = Query(default=None, pattern=r"^[a-z0-9][a-z0-9_.-]{0,99}$"),
              audience: str | None = Query(default=None, min_length=1, max_length=200),
              age: int | None = Query(default=None, ge=0, le=150),
              height_cm: int | None = Query(default=None, ge=0, le=300)):
    """无日期保留基础身份接口；有日期则解析已发布事实，未知条件保持未知。"""
    if visit_date is not None:
        return request.app.state.place_info.get_info(request.state.actor, place_id,
            PlaceInfoQuery(visit_date=visit_date, ticket_variant=ticket_variant,
                           visitor=VisitorContext(audience=audience, age=age, height_cm=height_cm)))
    if any(value is not None for value in (ticket_variant, audience, age, height_cm)):
        raise InputError("按票种或人群查询事实必须提供 visit_date")
    return request.app.state.places.get(request.state.actor, place_id)


@router.post("/places/{place_id}/query")
def query_place(request: Request, place_id: str, body: PlaceInfoQuery):
    """结构化查询拒绝额外身份/审核字段；管理员也只能从公共发布链取得结果。"""
    return request.app.state.place_info.get_info(request.state.actor, place_id, body)


@router.post("/admin/places")
def create_place(request: Request, body: PlaceInput):
    """管理权限由服务层检查，不通过请求字段或本地工作区头授予。"""
    return request.app.state.places.create(request.state.actor, body)


@router.patch("/admin/places/{place_id}")
def update_place(request: Request, place_id: str, body: PlaceUpdate):
    """身份完整替换必须提供预期版本，外部 ID 冲突则整次更新回滚。"""
    return request.app.state.places.update(request.state.actor, place_id, body)


@router.post("/admin/places/{place_id}/facts")
def create_fact(request: Request, place_id: str, body: FactInput):
    """只能保存未发布候选，不接受 status 或审核通过标记。"""
    return request.app.state.places.create_fact(request.state.actor, place_id, body)


@router.get("/admin/places/{place_id}/facts")
def list_facts(request: Request, place_id: str, visit_date: date | None = None,
               fact_type: Literal["opening_hours", "ticket", "reservation", "notice"] | None = None,
               variant_key: str | None = Query(default=None, pattern=r"^[a-z0-9][a-z0-9_.-]{0,99}$")):
    """日期仅标注声明的有效区间，候选始终 usable_for_planning=false。"""
    return request.app.state.places.list_facts(request.state.actor, place_id, visit_date=visit_date,
                                              fact_type=fact_type, variant_key=variant_key)


@router.get("/admin/places/{place_id}/facts/{fact_id}")
def get_fact(request: Request, place_id: str, fact_id: str, version: int | None = Query(default=None, ge=1)):
    """显式读取当前或历史候选，同样必须经过管理员检查。"""
    return request.app.state.places.get_fact(request.state.actor, place_id, fact_id, version)


@router.patch("/admin/places/{place_id}/facts/{fact_id}")
def update_fact(request: Request, place_id: str, fact_id: str, body: FactUpdate):
    """编辑追加不可变版本，保留原版本值和原文引用以供后续审核。"""
    return request.app.state.places.update_fact(request.state.actor, place_id, fact_id, body)


@router.post("/admin/places/{place_id}/facts/{fact_id}/reviews")
def review_fact(request: Request, place_id: str, fact_id: str, body: ReviewInput):
    """人工核对字段与原文、日期及条件，不能通过模型自报置信度批准。"""
    return request.app.state.public_knowledge.review_fact(request.state.actor, place_id, fact_id, body)


@router.post("/admin/places/{place_id}/facts/{fact_id}/publish")
def publish_fact(request: Request, place_id: str, fact_id: str, body: PublishInput):
    """冲突时返回显式 conflict 状态，双方保留依据并停止作为已发布事实。"""
    return request.app.state.public_knowledge.publish_fact(request.state.actor, place_id, fact_id, body)


@router.post("/admin/places/{place_id}/facts/{fact_id}/retract")
def retract_fact(request: Request, place_id: str, fact_id: str, body: RetractInput):
    """撤回明确版本，解决相关冲突但不自动恢复另一方。"""
    return request.app.state.public_knowledge.retract_fact(request.state.actor, place_id, fact_id, body)


@router.get("/admin/places/{place_id}/facts/{fact_id}/publication")
def publication_state(request: Request, place_id: str, fact_id: str):
    """查看所有事实版本发布状态及冲突记录，候选仍不暴露给普通用户。"""
    return request.app.state.public_knowledge.publication_state(request.state.actor, place_id, fact_id)


@router.get("/admin/places/{place_id}/facts/{fact_id}/history")
def fact_history(request: Request, place_id: str, fact_id: str):
    """先验证景点与事实归属，再列审核及发布轨迹。"""
    request.app.state.places.get_fact(request.state.actor, place_id, fact_id)
    return request.app.state.public_knowledge.history(request.state.actor, "fact", fact_id)
