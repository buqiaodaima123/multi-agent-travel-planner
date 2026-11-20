"""FastAPI 入口。"""

from __future__ import annotations

from contextlib import asynccontextmanager
import inspect
from pathlib import Path
from typing import Awaitable, Callable

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router
from app.api.internal import AgentRunRegistry, router as internal_router
from app.api.knowledge import router as knowledge_router
from app.api.places import router as places_router
from app.api.public_knowledge import router as public_knowledge_router
from app.api.service import TripService
from app.api.publications import Publications, router as publications_router
from app.auth import Actor, actor_scope
from app.config import Settings, get_settings
from app.errors import AppError, ConfigurationError
from app.internal_auth import build_actor_resolver
from app.memory.scope import OWNER_HEADER, owner_scope
from app.places.service import PlaceService
from app.places.query import PlaceInfoService
from app.photos import PhotoService
from app.map_images import MapImageService
from app.retrieval.public_updates import PublicUpdateService
from app.retrieval.guide_review import GuideReviewService
from app.retrieval.store import DocumentStore
from app.storage.db import Database, Repository
from app.workflow.graph import TripWorkflow

FRONTEND_DIR = Path(__file__).resolve().parents[2] / "frontend"


def create_app(
    settings: Settings | None = None,
    *,
    actor_resolver: Callable[[Request], Actor | Awaitable[Actor]] | None = None,
) -> FastAPI:
    """本地单用户直接启动；部署模式必须注入验证登录态的服务端解析器。

    解析器是 Python 依赖，不是 HTTP 参数。生产接入方负责验证签名、过期和会话
    撤销，再返回 Actor；没有解析器时启动失败，不静默退回 local_user。
    """
    settings = settings or get_settings()
    if settings.auth_mode == "internal" and actor_resolver is None:
        # Java 业务服务是唯一入口；Python 只信任用共享密钥签名的内部调用。
        actor_resolver = build_actor_resolver(settings.internal_api_secret)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        # 启动时失败而非模块导入时失败：宿主仍可导入 create_app 并注入自己的解析器。
        if settings.auth_mode != "local" and actor_resolver is None:
            raise ConfigurationError("部署身份模式必须接入已验证登录态的 Actor 解析器")
        repo = Repository(Database(settings.database_url or settings.resolve_database_path(), schema=settings.database_schema))
        store = DocumentStore(repo, settings)
        workflow = TripWorkflow(settings, repo, store)
        app.state.settings = settings
        app.state.repo = repo
        app.state.store = store
        app.state.knowledge = store.documents
        app.state.knowledge_search = store.search_service
        app.state.places = PlaceService(repo.db)
        app.state.place_info = PlaceInfoService(repo.db)
        app.state.public_knowledge = PublicUpdateService(repo.db)
        app.state.workflow = workflow
        app.state.service = TripService(settings, repo, store, workflow)
        app.state.publications = Publications(app.state.service)
        app.state.agent_runs = AgentRunRegistry(app.state.service)
        app.state.photos = PhotoService(settings)
        app.state.map_images = MapImageService(settings)
        app.state.guide_service = GuideReviewService(settings, repo, store, workflow)
        try:
            yield
        finally:
            app.state.agent_runs._executor.shutdown(wait=True, cancel_futures=True)
            app.state.service._executor.shutdown(wait=True)
            workflow.close()
            repo.db.close()

    app = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description="基于 LangGraph 的多 Agent 旅行规划助手",
        lifespan=lifespan,
    )
    origins = [origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins or ["*"],
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.middleware("http")
    async def workspace_scope(request: Request, call_next):
        """固定请求身份，并向同步端点及工作流传递同一上下文。

        本地模式的旧工作区头仅保留记忆分区用途，不能改变旅行和资料所有者。
        external 模式彻底忽略该头，记忆所有者也来自已验证 Actor。
        """
        try:
            if settings.auth_mode != "local":
                if actor_resolver is None:
                    raise AppError("身份服务未配置", code="unauthenticated", status_code=401)
                actor = actor_resolver(request)
                if inspect.isawaitable(actor):
                    actor = await actor
                if not isinstance(actor, Actor):
                    raise AppError("请先登录", code="unauthenticated", status_code=401)
            else:
                actor = Actor("local_user")
            request.state.actor = actor
            memory_owner = actor.user_id if settings.auth_mode != "local" else request.headers.get(OWNER_HEADER)
            with actor_scope(actor), owner_scope(memory_owner):
                return await call_next(request)
        except AppError as exc:
            # 中间件在路由异常处理层之外，需要用同一安全错误格式返回。
            return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    app.include_router(router)
    app.include_router(internal_router)
    app.include_router(publications_router)
    app.include_router(knowledge_router)
    app.include_router(places_router)
    app.include_router(public_knowledge_router)

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.to_dict())

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "error": {
                    "code": "invalid_request",
                    "message": "请求参数不合法",
                    # Pydantic 的自定义校验可能带 ValueError 对象，无法直接序列化。
                    # 只保留定位与原因，既保证 422，也不回显整份请求正文或凭据。
                    "details": [{"loc": item["loc"], "type": item["type"], "msg": item["msg"]}
                                for item in exc.errors()],
                }
            },
        )

    if FRONTEND_DIR.exists():
        app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

        @app.get("/", include_in_schema=False)
        def index() -> FileResponse:
            return FileResponse(FRONTEND_DIR / "index.html")

    return app


app = create_app()
