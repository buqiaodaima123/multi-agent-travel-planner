"""D2 管理路由：普通请求和模型不能授予来源、审核或发布权限。"""

from fastapi import APIRouter, Query, Request

from app.retrieval.public_contracts import (
    PublicDocumentInput, PublicDocumentUpdate, SourcePolicyInput, SourcePolicyUpdate,
    ReviewInput, PublishInput, RetractInput,
)

router = APIRouter(prefix="/api/admin/knowledge")


@router.post("/source-policies")
def create_policy(request: Request, body: SourcePolicyInput):
    """创建带机构、景点、页面和字段限制的来源规则。"""
    return request.app.state.public_knowledge.create_policy(request.state.actor, body)


@router.get("/source-policies/{policy_id}")
def get_policy(request: Request, policy_id: str, version: int | None = Query(default=None, ge=1)):
    """规则历史用于追溯当时发布依据，仍需管理权限。"""
    return request.app.state.public_knowledge.get_policy(request.state.actor, policy_id, version)


@router.get("/source-policies")
def list_policies(request: Request):
    """列出管理员可以维护的当前来源规则。"""
    return request.app.state.public_knowledge.list_policies(request.state.actor)


@router.patch("/source-policies/{policy_id}")
def update_policy(request: Request, policy_id: str, body: SourcePolicyUpdate):
    """规则更新同时收回旧规则支持的公开内容与事实。"""
    return request.app.state.public_knowledge.update_policy(request.state.actor, policy_id, body)


@router.post("/documents")
def create_public_candidate(request: Request, body: PublicDocumentInput):
    """手工导入公开原文，不能提交私人文档 ID 作为公共副本来源。"""
    return request.app.state.public_knowledge.create_candidate(request.state.actor, body)


@router.get("/documents")
def list_public_candidates(request: Request, place_id: str | None = Query(default=None, min_length=1, max_length=100)):
    """仅列管理侧候选元数据，普通检索依然只访问已发布资料。"""
    return request.app.state.public_knowledge.list_candidates(request.state.actor, place_id)


@router.get("/documents/{document_id}")
def get_public_candidate(request: Request, document_id: str, version: int | None = Query(default=None, ge=1)):
    """显式读取最新或历史公开候选，不绕过普通文档接口的发布检查。"""
    return request.app.state.public_knowledge.get_candidate(request.state.actor, document_id, version)


@router.patch("/documents/{document_id}")
def update_public_candidate(request: Request, document_id: str, body: PublicDocumentUpdate):
    """新候选不切换当前公开版本，等待新审核。"""
    return request.app.state.public_knowledge.update_candidate(request.state.actor, document_id, body)


@router.post("/documents/{document_id}/reviews")
def review_public_document(request: Request, document_id: str, body: ReviewInput):
    """记录管理员人工审核结论及完整快照。"""
    return request.app.state.public_knowledge.review_document(request.state.actor, document_id, body)


@router.post("/documents/{document_id}/publish")
def publish_public_document(request: Request, document_id: str, body: PublishInput):
    """消费通过审核的快照，原子切换指针与索引意图。"""
    return request.app.state.public_knowledge.publish_document(request.state.actor, document_id, body)


@router.post("/documents/{document_id}/retract")
def retract_public_document(request: Request, document_id: str, body: RetractInput):
    """带版本和原因撤回公开内容及派生事实。"""
    return request.app.state.public_knowledge.retract_document(request.state.actor, document_id, body)


@router.get("/documents/{document_id}/history")
def public_document_history(request: Request, document_id: str):
    """查看文档审核、发布、失效与撤回过程。"""
    return request.app.state.public_knowledge.history(request.state.actor, "document", document_id)
