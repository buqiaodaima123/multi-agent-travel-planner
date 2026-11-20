"""HTTP 路由。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Any

from fastapi import APIRouter, File, Form, Query, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from urllib.parse import quote

from app.api.schemas import (
    CreateTripRequest,
    DocumentCreateRequest,
    MemoryCreateRequest,
    MemoryUpdateRequest,
    MemorySearchRequest,
    MessageRequest,
    RequirementsUpdateRequest,
    RespondRequest,
    TripExportRequest,
    TripSaveRequest,
    CollaborationRevisionRequest,
    DayEditRequest,
)
from app.errors import InputError, NotFoundError
from app.agents.catalog import describe_agents
from app.tools.fixtures import DEMO_GUIDE

router = APIRouter(prefix="/api")


@router.post("/memory/search")
def search_memory(request: Request, body: MemorySearchRequest) -> dict[str, Any]:
    """返回适用约束、偏好及可解释的排除/澄清结果。"""
    return _service(request).search_memories(body)


def _service(request: Request):
    return request.app.state.service


@router.get("/health")
def health(request: Request) -> dict[str, Any]:
    settings = request.app.state.settings
    repo = request.app.state.repo
    db_ok = True
    db_error = None
    try:
        repo.list_trips(1)
    except Exception as exc:  # pragma: no cover - 运行环境错误
        db_ok = False
        db_error = str(exc)
    issues = settings.config_issues()
    blocking = any(issue.get("level") == "error" for issue in issues)
    return {
        "status": "ok" if db_ok and not blocking else "configuration_required",
        "app": settings.app_name,
        "version": settings.app_version,
        "db": {"ok": db_ok, "error": db_error},
        "offline_demo": settings.offline_demo,
        "config": settings.public_config(),
        "issues": issues,
    }


@router.get("/config")
def config(request: Request) -> dict[str, Any]:
    return request.app.state.settings.public_config()


@router.get("/map/image")
def map_image(request: Request, lon: float = Query(ge=-180, le=180),
              lat: float = Query(ge=-85, le=85), zoom: int = Query(ge=1, le=17),
              width: int = Query(ge=64, le=1024), height: int = Query(ge=64, le=1024)):
    data = request.app.state.map_images.image(lon=lon, lat=lat, zoom=zoom, width=width, height=height)
    return Response(data, media_type="image/png", headers={"Cache-Control": "private, max-age=300",
                                                          "X-Content-Type-Options": "nosniff"})


@router.get("/agents")
def agents(request: Request) -> dict[str, Any]:
    """只读展示职责与执行方式，便于核对框架；不返回会话、密钥或任何用户资料。"""
    return {"prompt_version": request.app.state.settings.prompt_version, "agents": describe_agents()}


@router.get("/demo/guide")
def demo_guide() -> dict[str, str]:
    return {"title": "杭州三日精华游（演示攻略）", "content": DEMO_GUIDE}


@router.get("/trips")
def list_trips(request: Request) -> list[dict[str, Any]]:
    return _service(request).list_trips()


@router.post("/trips")
def create_trip(request: Request, body: CreateTripRequest) -> dict[str, Any]:
    return _service(request).create_trip(
        message=body.message,
        requirements=body.requirements,
        title=body.title,
    )


@router.get("/trips/{trip_id}")
def get_trip(request: Request, trip_id: str) -> dict[str, Any]:
    return _service(request).view(trip_id)


@router.get('/trips/{trip_id}/transport-candidates')
def transport_candidates(request:Request,trip_id:str,direction:str='outbound',route_type:str='all',
                         offset:int=Query(0,ge=0),limit:int=Query(20,ge=1,le=50),budget:str='all'):
    from app.tools.candidate_catalog import candidates_page
    return candidates_page(request.app.state.repo,trip_id,direction=direction,route_type=route_type,
                           offset=offset,limit=limit,budget=budget)


@router.patch("/trips/{trip_id}/requirements")
def update_requirements(request: Request, trip_id: str, body: RequirementsUpdateRequest) -> dict[str, Any]:
    return _service(request).update_requirements(trip_id, body.requirements, body.continue_run)


@router.post("/trips/{trip_id}/messages")
def post_message(request: Request, trip_id: str, body: MessageRequest) -> dict[str, Any]:
    return _service(request).send_message(trip_id, body.message, background=True)


@router.post("/trips/{trip_id}/plan")
def execute_conditions(request: Request, trip_id: str) -> dict[str, Any]:
    return _service(request).begin_plan(trip_id)


@router.post("/trips/{trip_id}/collaboration-revisions")
def collaboration_revision(request: Request, trip_id: str, body: CollaborationRevisionRequest):
    return _service(request).begin_collaboration_revision(trip_id, body)


@router.get("/trips/{trip_id}/collaboration-revisions/{request_id}")
def collaboration_revision_status(request: Request, trip_id: str, request_id: str):
    return _service(request).collaboration_revision_status(trip_id, request_id)


@router.post("/trips/{trip_id}/conditions/undo")
def undo_conditions(request: Request, trip_id: str) -> dict[str, Any]:
    return _service(request).undo_conditions(trip_id)


@router.post("/trips/{trip_id}/conditions/discard")
def discard_conditions(request: Request, trip_id: str) -> dict[str, Any]:
    return _service(request).undo_conditions(trip_id, all_changes=True)


@router.post("/trips/{trip_id}/respond")
def respond(request: Request, trip_id: str, body: RespondRequest) -> dict[str, Any]:
    return _service(request).respond(trip_id, body.action, body.requirements_patch)


@router.post("/trips/{trip_id}/cancel")
def cancel_pending(request: Request, trip_id: str) -> dict[str, Any]:
    return _service(request).cancel_pending(trip_id)


@router.get("/trips/{trip_id}/events")
def events(
    request: Request, trip_id: str, after_id: int | None = Query(default=None, ge=0)
) -> list[dict[str, Any]]:
    return _service(request).events(trip_id, after_id=after_id)


@router.get("/trips/{trip_id}/history")
def interaction_history(request: Request, trip_id: str,
                        after_seq: int = Query(default=0, ge=0), limit: int = Query(default=100, ge=1, le=200)):
    """只读分页查询当前用户旅行的交互；与运行事件分开，不返回工具或文档原始正文。"""
    return _service(request).workflow.history.list(trip_id, after_seq=after_seq, limit=limit)


@router.post("/trips/{trip_id}/save")
def save_trip(request: Request, trip_id: str, body: TripSaveRequest):
    return _service(request).save_trip(trip_id, body.target_id)


@router.post("/trips/{trip_id}/export")
def export_trip(request: Request, trip_id: str, body: TripExportRequest):
    """生成可分享文件；导出草案时通过原工作流保存版本，服务端不保留文件副本。"""
    data, filename = _service(request).export_trip(trip_id, body.format, body.target_id)
    return Response(data, media_type="application/pdf" if body.format == "pdf" else "image/png",
        headers={"Content-Disposition": "attachment; filename*=UTF-8''" + quote(filename), "Cache-Control": "no-store"})


@router.get("/trips/{trip_id}/photos")
def trip_photo(request: Request, trip_id: str, item_id: str | None = Query(default=None, max_length=100)):
    """无 item_id 查询城市封面；有 ID 仅为当前行程中的景点配图。"""
    view = _service(request).view(trip_id)  # 沿用旅行所有者检查，不接受任意私密查询文本。
    version = view["draft"] or view["accepted_version"]
    if not version:
        raise InputError("请先生成行程，再查看配图")
    days = version["days"]
    if view["proposal"]:
        replacements = {day["day_index"]: day for day in view["proposal"]["days"]}
        days = [replacements.get(day["day_index"], day) for day in days]
    place = None
    if item_id:
        item = next((item for day in days for item in day["items"]
                     if item["id"] == item_id and item["type"] == "sight"), None)
        if item is None:
            raise NotFoundError("当前行程没有这个景点")
        place = (item.get("location") or {}).get("name") or item["title"]
    result = request.app.state.photos.lookup(view["requirements"]["destination_city"], place)
    return JSONResponse(result, headers={"Cache-Control": "no-store"})


@router.put("/trips/{trip_id}/days")
def edit_itinerary_day(request: Request, trip_id: str, body: DayEditRequest):
    from app.domain.itinerary_edit import edit_day
    return edit_day(_service(request), trip_id, body)


@router.get("/trips/{trip_id}/poi-candidates")
def itinerary_candidates(request: Request, trip_id: str):
    service = _service(request)
    service.repo.require_trip(trip_id)
    return service.workflow.get_state(trip_id).get("pois", [])


@router.get("/trips/{trip_id}/documents")
def list_documents(request: Request, trip_id: str) -> list[dict[str, Any]]:
    service = _service(request)
    trip = service.repo.get_trip(trip_id)
    if not trip:
        raise NotFoundError("旅行不存在")
    return service.view(trip_id)["documents"]


@router.post("/trips/{trip_id}/documents")
def add_document(request: Request, trip_id: str, body: DocumentCreateRequest) -> dict[str, Any]:
    return _service(request).add_document(
        trip_id,
        title=body.title,
        content=body.content,
        kind=body.kind,
        source=body.source,
        published_at=body.published_at,
    )


@router.post("/trips/{trip_id}/documents/upload")
async def upload_document(
    request: Request,
    trip_id: str,
    file: UploadFile = File(...),
    title: str = Form(default=""),
    published_at: str | None = Form(default=None),
) -> dict[str, Any]:
    raw = await file.read()
    if len(raw) > 1_000_000:
        raise InputError("上传文件过大（上限 1MB）")
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            content = raw.decode("gb18030")
        except UnicodeDecodeError as exc:
            raise InputError("文件必须是 UTF-8 或 GB18030 编码的文本") from exc
    parsed_date: date | None = None
    if published_at:
        try:
            parsed_date = date.fromisoformat(published_at)
        except ValueError as exc:
            raise InputError("发布日期格式应为 YYYY-MM-DD") from exc
    return _service(request).add_document(
        trip_id,
        title=title or Path(file.filename or "上传攻略").stem,
        content=content,
        source=f"upload:{file.filename or 'unknown'}",
        published_at=parsed_date,
    )


@router.post("/trips/{trip_id}/documents/{document_id}/review")
def review_document(request: Request, trip_id: str, document_id: str) -> dict[str, Any]:
    review = request.app.state.guide_service.review(trip_id, document_id)
    return review.model_dump(mode="json")


@router.get("/memory")
def list_memory(request: Request) -> dict[str, Any]:
    return _service(request).list_memories()


@router.post("/memory")
def save_memory(request: Request, body: MemoryCreateRequest) -> dict[str, Any]:
    """用户主动保存的长期偏好直接生效；协调 Agent 仅使用建议入口。"""
    return _service(request).save_memory(body)


@router.post("/memory/proposals")
def propose_memory(request: Request, body: MemoryCreateRequest) -> dict[str, Any]:
    """兼容手动或 Agent 提出的候选记忆，必须另行确认。"""
    return _service(request).propose_memory(body)


@router.get("/memory/{memory_id}")
def get_memory(request: Request, memory_id: str) -> dict[str, Any]:
    """按当前本地工作区读取单条记忆。"""
    return _service(request).get_memory(memory_id)


@router.get("/memory/{memory_id}/history")
def memory_history(request: Request, memory_id: str) -> dict[str, Any]:
    """查看被替代的内容和来源；此接口不把历史版本重新设为生效。"""
    return _service(request).memory_history(memory_id)


@router.post("/memory/{memory_id}/confirm")
def confirm_memory(request: Request, memory_id: str) -> dict[str, Any]:
    return _service(request).confirm_memory(memory_id)


@router.post("/memory/{memory_id}/reject")
def reject_memory(request: Request, memory_id: str) -> dict[str, Any]:
    return _service(request).reject_memory(memory_id)


@router.patch("/memory/{memory_id}")
def update_memory(request: Request, memory_id: str, body: MemoryUpdateRequest) -> dict[str, Any]:
    return _service(request).update_memory(memory_id, body)


@router.delete("/memory/{memory_id}")
def delete_memory(request: Request, memory_id: str, expected_version: int | None = Query(default=None, ge=1)) -> dict[str, Any]:
    """允许客户端提交版本以防误删用户刚刚修改的记忆。"""
    return _service(request).delete_memory(memory_id, expected_version)
