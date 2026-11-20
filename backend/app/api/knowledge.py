"""知识 HTTP 接口：私人资料管理与公共/私人检索，身份始终由服务端绑定。"""

from __future__ import annotations

from fastapi import APIRouter, Query, Request

from app.errors import NotFoundError
from app.retrieval.contracts import PrivateDocumentInput, PrivateDocumentUpdate, KnowledgeQuery

router = APIRouter(prefix="/api/knowledge")


@router.post("/search")
def search_knowledge(request: Request, body: KnowledgeQuery):
    """身份由已验证请求绑定；返回当前片段、来源、命中通道及降级原因。"""
    return request.app.state.knowledge_search.search(request.state.actor, body)


@router.post("/documents")
def create_document(request: Request, body: PrivateDocumentInput):
    """创建个人通用或旅行专用资料，索引状态明确为 pending。"""
    return request.app.state.knowledge.create_private(request.state.actor, body)


@router.get("/documents")
def list_documents(request: Request, trip_id: str | None = Query(default=None)):
    """列出本人的资料；指定旅行时同时展示可复用的个人通用资料。"""
    return request.app.state.knowledge.repo.list(request.state.actor, trip_id=trip_id, include_general=True)


@router.get("/documents/{document_id}")
def get_document(request: Request, document_id: str):
    """读取当前正文与分块，全文阅读不依赖空查询。"""
    return request.app.state.knowledge.repo.get(request.state.actor, document_id)


@router.get("/documents/{document_id}/versions/{version}")
def get_version(request: Request, document_id: str, version: int):
    """显式查看历史版本，仍校验当前资源归属。"""
    return request.app.state.knowledge.repo.get(request.state.actor, document_id, version)


@router.get("/documents/{document_id}/versions/{version}/chunks/{chunk_id}")
def get_citation(request: Request, document_id: str, version: int, chunk_id: str):
    """引用 URL 不是访问凭证；正文版本和片段必须同时匹配。"""
    doc = request.app.state.knowledge.repo.get(request.state.actor, document_id, version)
    for chunk in doc.chunks:
        if chunk.id == chunk_id:
            return chunk
    raise NotFoundError("引用片段不存在")


@router.get("/documents/{document_id}/index-status")
def index_status(request: Request, document_id: str):
    """任务状态也受文档权限保护，包含尝试次数、错误和绑定的向量空间。"""
    return request.app.state.knowledge.repo.jobs(request.state.actor, document_id)


@router.patch("/documents/{document_id}")
def update_document(request: Request, document_id: str, body: PrivateDocumentUpdate):
    """请求提供完整新内容和预期版本，冲突由服务层返回 409。"""
    return request.app.state.knowledge.update_private(request.state.actor, document_id, body)


@router.delete("/documents/{document_id}")
def delete_document(request: Request, document_id: str, expected_version: int = Query(ge=1)):
    """校验版本后删除全部私人正文与派生索引；取消旧任务以阻止后续写回。"""
    request.app.state.knowledge.delete_private(request.state.actor, document_id, expected_version)
    return {"deleted": True, "document_id": document_id}
