"""应用配置。

配置来源只有两处：进程环境变量和项目根目录/后端的 .env 文件。
不会读取其他项目的 .env，也不会在缺少配置时隐式降级为真实模型调用。

真实模式（默认）缺少 LLM Key 时，规划接口会明确返回配置错误；
离线演示模式（TRAVEL_OFFLINE_DEMO=1）只使用带 fixture 标记的固定数据，
用于验证状态流与约束，不能当作真实票价或真实攻略结论。
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any, Callable, Literal

from pydantic import AliasChoices, Field, SecretStr, field_validator
from pydantic_settings import (
    BaseSettings,
    DotEnvSettingsSource,
    EnvSettingsSource,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
)

BACKEND_DIR = Path(__file__).resolve().parent.parent
PROJECT_ROOT = BACKEND_DIR.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(PROJECT_ROOT / ".env", BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
        # 同时接受 Python 字段名和环境变量别名，让显式构造的运行配置真正生效。
        # 例如 prompt_version="v2" 不能因字段别名为 TRAVEL_PROMPT_VERSION 而被忽略。
        populate_by_name=True,
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: EnvSettingsSource,
        dotenv_settings: DotEnvSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource | Callable[[], dict[str, Any]], ...]:
        """优先使用项目专用 LLM 配置，避免全局 OPENAI 别名串入其他服务。

        默认配置源按来源排序，会让进程中的 OPENAI_API_KEY 覆盖 .env 的
        LLM_API_KEY，造成密钥、地址分别来自不同配置。三个 LLM 字段分别先查
        专用名称：显式构造参数 > 进程 LLM_* > .env LLM_*；只有专用名称缺省时
        才使用原有 OPENAI_* / LLM_MODEL_ID 别名。其他配置仍保持原有来源顺序。
        空的专用值也视为显式配置，不能悄悄借用全局密钥。
        """
        def primary_llm_settings() -> dict[str, Any]:
            """复用配置源已解析的数据，保留大小写与多个 .env 文件的既定规则。"""
            values: dict[str, Any] = {}
            for name in ("LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL"):
                for source in (env_settings, dotenv_settings):
                    lookup = name if source.case_sensitive else name.lower()
                    if lookup in source.env_vars:
                        values[name] = source.env_vars[lookup]
                        break
            return values

        return init_settings, primary_llm_settings, env_settings, dotenv_settings, file_secret_settings

    app_name: str = "行间 · 多 Agent 旅行规划助手"
    app_version: str = "0.1.0"
    debug: bool = False
    # local：固定 local_user；external：宿主注入解析器；internal：只接受 Java 服务签名的内部调用。
    auth_mode: Literal["local", "external", "internal"] = Field(default="local", validation_alias="TRAVEL_AUTH_MODE")
    # Java 业务服务与 Python Agent 服务之间的共享签名密钥；只在 internal 模式使用。
    internal_api_secret: str = Field(default="", validation_alias=AliasChoices("TRAVEL_INTERNAL_SECRET"))
    host: str = Field(default="127.0.0.1", validation_alias=AliasChoices("TRAVEL_HOST"))
    port: int = Field(default=8010, validation_alias=AliasChoices("TRAVEL_PORT"))
    cors_origins: str = Field(
        default="http://127.0.0.1:8010,http://localhost:8010,http://127.0.0.1:5173",
        validation_alias=AliasChoices("TRAVEL_CORS_ORIGINS"),
    )

    data_dir: Path = Field(default=BACKEND_DIR / "data", validation_alias=AliasChoices("TRAVEL_DATA_DIR", "DATA_DIR"))
    database_path: Path | None = Field(default=None, validation_alias=AliasChoices("TRAVEL_DATABASE_PATH"))
    checkpoint_path: Path | None = Field(default=None, validation_alias=AliasChoices("TRAVEL_CHECKPOINT_PATH"))
    database_url: str = Field(default="", validation_alias="TRAVEL_DATABASE_URL", repr=False)
    database_schema: str = Field(default="agent", validation_alias="TRAVEL_DATABASE_SCHEMA")
    checkpoint_url: str = Field(default="", validation_alias="TRAVEL_CHECKPOINT_URL", repr=False)
    checkpoint_schema: str = Field(default="agent_checkpoint", validation_alias="TRAVEL_CHECKPOINT_SCHEMA")
    redis_url: SecretStr = Field(default=SecretStr(""), validation_alias="TRAVEL_REDIS_URL")
    redis_namespace: str = Field(default="xingjian", validation_alias="TRAVEL_REDIS_NAMESPACE")

    @field_validator("database_url", "checkpoint_url")
    @classmethod
    def postgres_urls(cls, value):
        if value and not value.startswith(("postgresql://", "postgres://")):
            raise ValueError("Database URL must use postgresql:// or postgres://")
        return value

    # 离线演示：只使用明确标记的 fixture 数据与规则式规划器
    offline_demo: bool = Field(
        default=False,
        validation_alias=AliasChoices("TRAVEL_OFFLINE_DEMO", "OFFLINE_DEMO"),
    )

    # LLM（OpenAI 兼容接口，可指向 DeepSeek 等）
    llm_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("LLM_API_KEY", "OPENAI_API_KEY"),
    )
    llm_base_url: str = Field(
        default="https://api.openai.com/v1",
        validation_alias=AliasChoices("LLM_BASE_URL", "OPENAI_BASE_URL"),
    )
    llm_model: str = Field(
        default="gpt-4o-mini",
        validation_alias=AliasChoices("LLM_MODEL", "OPENAI_MODEL", "LLM_MODEL_ID"),
    )
    llm_temperature: float = 0.2
    llm_timeout_seconds: float = 90.0
    # 模型容量与应用预算分开。未识别的提供方/模型必须显式配置两项容量，不猜规格。
    llm_context_window: int | None = Field(default=None, ge=1, validation_alias="TRAVEL_LLM_CONTEXT_WINDOW")
    llm_max_output_tokens: int | None = Field(default=None, ge=1, validation_alias="TRAVEL_LLM_MAX_OUTPUT_TOKENS")
    context_profiles: dict[str, dict[str, int]] = Field(default_factory=dict, validation_alias="TRAVEL_CONTEXT_PROFILES")
    # 官方 Flash 默认加载内置分词器；手动指定时绑定标识须匹配端点、模型和规格版本。
    context_tokenizer_path: Path | None = Field(default=None, validation_alias="TRAVEL_CONTEXT_TOKENIZER_PATH")
    context_tokenizer_binding: str = Field(default="", validation_alias="TRAVEL_CONTEXT_TOKENIZER_BINDING")
    # 历史软额度及近期完整交互份额按实际输入预算分配，不用固定消息条数触发压缩。
    context_history_share: float = Field(default=0.25, gt=0, le=0.5, validation_alias="TRAVEL_CONTEXT_HISTORY_SHARE")
    context_recent_share: float = Field(default=0.4, gt=0, le=1, validation_alias="TRAVEL_CONTEXT_RECENT_SHARE")
    # 当前统一使用完整角色契约 v2；保留版本配置用于后续升级和运行记录追溯。
    prompt_version: str = Field(default="v2", validation_alias=AliasChoices("TRAVEL_PROMPT_VERSION"))

    # 工具
    hotel_quotes_provider: Literal["gateway", "flyai"] = Field(default="gateway", validation_alias="TRAVEL_HOTEL_QUOTES_PROVIDER")
    hotel_quotes_url: str = Field(default="", validation_alias="TRAVEL_HOTEL_QUOTES_URL")
    hotel_quotes_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="TRAVEL_HOTEL_QUOTES_API_KEY")
    flyai_api_key: SecretStr = Field(default=SecretStr(""), validation_alias="FLYAI_API_KEY")
    # 可选配图服务，独立于规划；密钥不进入前端或公开配置。
    unsplash_access_key: SecretStr = Field(default=SecretStr(""), validation_alias="UNSPLASH_ACCESS_KEY")
    amap_api_key: str = Field(
        default="",
        validation_alias=AliasChoices("AMAP_API_KEY", "AMAP_MAPS_API_KEY"),
    )
    tool_timeout_seconds: float = Field(
        default=15.0, gt=0, validation_alias=AliasChoices("TRAVEL_TOOL_TIMEOUT_SECONDS")
    )
    transport_tool_timeout_seconds: float = Field(default=45.0, gt=0, validation_alias="TRAVEL_TRANSPORT_TOOL_TIMEOUT_SECONDS")
    # 必查直达分段使用交通总预算；可选中转分段独立限时，避免耗尽后续查询机会。
    transport_leg_timeout_seconds: float = Field(default=15.0, gt=0, validation_alias="TRAVEL_TRANSPORT_LEG_TIMEOUT_SECONDS")
    # 只限制 initialize + tools/list；重连仅限尚未发出业务查询的握手阶段。
    mcp_setup_timeout_seconds: float = Field(default=8.0, gt=0, validation_alias="TRAVEL_MCP_SETUP_TIMEOUT_SECONDS")
    # 累计执行时间不包含用户等待确认；预算随 run 持久化，节点重建不会重新获得额度。
    tool_total_seconds: float = Field(default=180.0, gt=0, validation_alias="TRAVEL_TOOL_TOTAL_SECONDS")
    max_tool_calls_per_run: int = Field(default=128, ge=1, validation_alias="TRAVEL_MAX_TOOL_CALLS_PER_RUN")
    # 默认不重试；只有服务端清单允许的只读瞬时错误可启用，且与首次请求共用截止时间。
    tool_max_retries: int = Field(default=0, ge=0, le=2, validation_alias="TRAVEL_TOOL_MAX_RETRIES")

    # 交通数据源：fixture（离线演示）| mcp（飞常准 Tripmatch 等 MCP 服务）
    transport_provider: Literal["fixture", "mcp"] = Field(
        default="fixture", validation_alias=AliasChoices("TRAVEL_TRANSPORT_PROVIDER")
    )
    tripmate_mcp_url: str = Field(
        default="", validation_alias=AliasChoices("TRIPMATE_MCP_URL", "TRAVEL_TRIPMATE_MCP_URL")
    )
    tripmate_mcp_token: str = Field(
        default="", validation_alias=AliasChoices("TRIPMATE_MCP_TOKEN", "TRAVEL_TRIPMATE_MCP_TOKEN")
    )
    transport_max_queries: int = Field(
        default=12, ge=1, validation_alias=AliasChoices("TRAVEL_TRANSPORT_MAX_QUERIES")
    )
    # MCP 的协议发现不计付费次数；每次实际业务请求（含分页）独立占用积分预留。
    transport_max_cost_credits: int = Field(default=300, ge=0, validation_alias="TRAVEL_TRANSPORT_MAX_COST_CREDITS")
    transport_call_cost_credits: int = Field(default=25, ge=0, validation_alias="TRAVEL_TRANSPORT_CALL_COST_CREDITS")
    mcp_max_tool_pages: int = Field(default=4, ge=1, le=20, validation_alias="TRAVEL_MCP_MAX_TOOL_PAGES")
    mcp_max_response_bytes: int = Field(default=2097152, ge=1024, validation_alias="TRAVEL_MCP_MAX_RESPONSE_BYTES")
    transport_max_source_records: int = Field(default=5000, ge=1, le=10000, validation_alias="TRAVEL_TRANSPORT_MAX_SOURCE_RECORDS")
    # 航空地点默认动态查询；编码表仅作为可选部署覆盖，响应映射仍须核对供应商契约。
    tripmate_city_codes: dict[str, str] = Field(default_factory=dict, validation_alias="TRIPMATE_CITY_CODES")
    tripmate_contracts: dict[str, dict[str, Any]] = Field(default_factory=dict, validation_alias="TRIPMATE_CONTRACTS")
    transport_refresh_seconds: int = Field(default=300, ge=1, validation_alias="TRAVEL_TRANSPORT_REFRESH_SECONDS")
    transport_search_max_transfers: int = Field(default=2, ge=0, le=3, validation_alias="TRAVEL_TRANSPORT_SEARCH_MAX_TRANSFERS")
    transport_access_max_km: int = Field(default=350, ge=10, le=1200, validation_alias="TRAVEL_TRANSPORT_ACCESS_MAX_KM")
    transport_search_hubs: int = Field(default=3, ge=0, le=8, validation_alias="TRAVEL_TRANSPORT_SEARCH_HUBS")
    transport_combination_limit: int = Field(default=20000, ge=100, le=100000, validation_alias="TRAVEL_TRANSPORT_COMBINATION_LIMIT")

    # 运行上限
    max_model_calls_per_run: int = Field(
        default=16, validation_alias=AliasChoices("TRAVEL_MAX_MODEL_CALLS_PER_RUN")
    )
    max_validation_repairs: int = Field(
        default=2, validation_alias=AliasChoices("TRAVEL_MAX_VALIDATION_REPAIRS")
    )
    max_poi_candidates: int = Field(
        default=10, validation_alias=AliasChoices("TRAVEL_MAX_POI_CANDIDATES")
    )
    max_transport_candidates: int = Field(
        default=8, validation_alias=AliasChoices("TRAVEL_MAX_TRANSPORT_CANDIDATES")
    )
    # 参与往返组合与预算比较的计算池上限；展示数量不能决定后端计算范围。
    max_transport_pool: int = Field(
        default=40, ge=8, le=400, validation_alias=AliasChoices("TRAVEL_MAX_TRANSPORT_POOL")
    )

    # 指南时效
    guide_stale_days: int = Field(
        default=365, validation_alias=AliasChoices("TRAVEL_GUIDE_STALE_DAYS")
    )

    # ---- 记忆检索（阶段 3.1-3.5）----
    # 旧环境变量仅兼容配置加载，不再用于裁剪硬限制；所有适用限制必须完整校验。
    memory_max_constraints: int = Field(
        default=12, validation_alias=AliasChoices("TRAVEL_MEMORY_MAX_CONSTRAINTS")
    )
    # 向量通道默认开启；离线/无外部依赖时使用确定性哈希向量，不联网。
    memory_vector_enabled: bool = Field(
        default=True, validation_alias=AliasChoices("TRAVEL_MEMORY_VECTOR_ENABLED")
    )
    memory_vector_dim: int = Field(
        default=256, validation_alias=AliasChoices("TRAVEL_MEMORY_VECTOR_DIM")
    )
    # 阶段 4.1：真实模式使用用户指定的硅基流动模型；离线演示强制哈希，不发网络请求。
    # Embedding 与聊天模型独立配置，不借用 LLM_API_KEY 或 LLM_BASE_URL。
    embedding_provider: Literal["siliconflow", "hashing"] = Field(
        default="siliconflow", validation_alias="TRAVEL_EMBEDDING_PROVIDER"
    )
    embedding_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias=AliasChoices("EMBEDDING_API_KEY", "SILICONFLOW_API_KEY")
    )
    embedding_base_url: str = Field(
        default="https://api.siliconflow.cn/v1", validation_alias="EMBEDDING_BASE_URL"
    )
    embedding_model: str = Field(
        default="Qwen/Qwen3-Embedding-8B", validation_alias="EMBEDDING_MODEL"
    )
    embedding_dimension: int = Field(default=4096, ge=1, le=16384, validation_alias="EMBEDDING_DIMENSION")
    embedding_index_version: str = Field(default="travel-text-v1", min_length=1, validation_alias="EMBEDDING_INDEX_VERSION")
    embedding_timeout_seconds: float = Field(default=10.0, gt=0, le=120, validation_alias="EMBEDDING_TIMEOUT_SECONDS")
    # 一个批量操作共享时间预算；不自动重试，避免交互请求叠加等待和重复计费。
    embedding_batch_size: int = Field(default=32, ge=1, le=32, validation_alias="EMBEDDING_BATCH_SIZE")
    # 字符限制是本应用的传输保护，不冒充模型 token 窗口；超限明确失败，不静默截断。
    embedding_max_input_chars: int = Field(default=8000, ge=1, le=16000, validation_alias="EMBEDDING_MAX_INPUT_CHARS")
    # 4096 维的 Python 浮点元组占用明显高于哈希向量；限制长期缓存条数以控制内存。
    memory_vector_cache_entries: int = Field(default=512, ge=1, le=4096, validation_alias="TRAVEL_MEMORY_VECTOR_CACHE_ENTRIES")
    # 知识库精确扫描有显式容量上限；超限要求收窄范围，不静默截断候选。
    kb_max_chunks: int = Field(default=1000, ge=1, le=100_000, validation_alias="TRAVEL_KB_MAX_CHUNKS")
    kb_recall_k: int = Field(default=20, ge=1, le=100, validation_alias="TRAVEL_KB_RECALL_K")
    kb_rrf_constant: int = Field(default=60, ge=1, le=1000, validation_alias="TRAVEL_KB_RRF_CONSTANT")
    kb_lease_seconds: int = Field(default=180, ge=30, le=1800, validation_alias="TRAVEL_KB_LEASE_SECONDS")
    kb_max_retries: int = Field(default=2, ge=0, le=5, validation_alias="TRAVEL_KB_MAX_RETRIES")
    kb_retry_seconds: float = Field(default=5.0, gt=0, le=300, validation_alias="TRAVEL_KB_RETRY_SECONDS")
    # 无答案门槛必须与模型空间匹配；未校准时不凭任意正相似度返回语义单通道命中。
    kb_profile_fingerprint: str = Field(default="", validation_alias="TRAVEL_KB_PROFILE_FINGERPRINT")
    kb_vector_min_score: float | None = Field(default=None, ge=-1, le=1, validation_alias="TRAVEL_KB_VECTOR_MIN_SCORE")
    kb_keyword_min_coverage: float = Field(default=0.35, ge=0, le=1, validation_alias="TRAVEL_KB_KEYWORD_MIN_COVERAGE")
    # 三路召回权重：结构化命中是确定事实，权重最高；向量只做加分。
    memory_rank_structured: float = Field(
        default=1.0, validation_alias=AliasChoices("TRAVEL_MEMORY_RANK_STRUCTURED")
    )
    memory_rank_keyword: float = Field(
        default=0.6, validation_alias=AliasChoices("TRAVEL_MEMORY_RANK_KEYWORD")
    )
    memory_rank_vector: float = Field(
        default=0.4, validation_alias=AliasChoices("TRAVEL_MEMORY_RANK_VECTOR")
    )

    def _resolve_path(self, path: Path | str) -> Path:
        resolved = Path(path)
        if not resolved.is_absolute():
            resolved = PROJECT_ROOT / resolved
        resolved.parent.mkdir(parents=True, exist_ok=True)
        return resolved

    def resolve_database_path(self) -> Path:
        return self._resolve_path(self.database_path or (self.data_dir / "travel.db"))

    def resolve_checkpoint_path(self) -> Path:
        return self._resolve_path(self.checkpoint_path or (self.data_dir / "checkpoints.sqlite"))

    @property
    def llm_configured(self) -> bool:
        return bool(self.llm_api_key.strip() and self.llm_model.strip())

    @property
    def amap_configured(self) -> bool:
        return bool(self.amap_api_key.strip())

    @property
    def hotel_search_configured(self) -> bool:
        if self.hotel_quotes_provider == "flyai":
            return bool(self.flyai_api_key.get_secret_value().strip())
        return bool(self.hotel_quotes_url.strip())

    @property
    def transport_mcp_configured(self) -> bool:
        return bool(self.tripmate_mcp_url.strip() and self.tripmate_mcp_token.strip())

    @property
    def effective_embedding_provider(self) -> str:
        """离线模式具有最高优先级，即使配置了有效密钥也不会联网。"""
        return "hashing" if self.offline_demo else self.embedding_provider

    @property
    def embedding_configured(self) -> bool:
        """表示配置完整，不代表远端连通性或模型效果已经验收。"""
        return bool(self.embedding_api_key.get_secret_value().strip()
                    and self.embedding_base_url.strip() and self.embedding_model.strip())

    @property
    def effective_transport_provider(self) -> str:
        if self.offline_demo:
            return "fixture"
        if self.transport_provider == "mcp" and self.transport_mcp_configured:
            return "mcp"
        if self.transport_provider == "mcp":
            return "mcp-unconfigured"
        return "unconfigured"

    def config_issues(self) -> list[dict[str, str]]:
        """返回可展示给前端的配置状态，不包含任何密钥内容。"""
        issues: list[dict[str, str]] = []
        if self.auth_mode == "internal" and not self.internal_api_secret.strip():
            issues.append({
                "level": "error", "code": "internal_secret_missing",
                "message": "TRAVEL_AUTH_MODE=internal 时必须配置 TRAVEL_INTERNAL_SECRET，否则所有内部调用都会被拒绝。",
            })
        if self.memory_vector_enabled and self.effective_embedding_provider == "siliconflow" and not self.embedding_configured:
            issues.append({
                "level": "warning", "code": "embedding_not_configured",
                "message": "未完整配置 Embedding 服务，记忆查询将降级为结构化与关键词检索；请填写 EMBEDDING_API_KEY。",
            })
        if self.offline_demo:
            issues.append(
                {
                    "level": "warning",
                    "code": "offline_demo",
                    "message": "当前为离线演示模式：票价、天气、景点、路线均为标记过的 fixture 数据，不是真实查询结果。",
                }
            )
        elif not self.llm_configured:
            issues.append(
                {
                    "level": "error",
                    "code": "llm_not_configured",
                    "message": "未配置 LLM_API_KEY，无法调用规划/核验 Agent；请填写 .env，或显式开启 TRAVEL_OFFLINE_DEMO=1 体验状态流。",
                }
            )
        if not self.offline_demo and self.transport_provider == "fixture":
            issues.append(
                {
                    "level": "error",
                    "code": "transport_fixture_in_real_mode",
                    "message": "真实模式未配置可用交通服务，不会使用固定演示班次。请设置 TRAVEL_TRANSPORT_PROVIDER=mcp 并配置对应服务。",
                }
            )
        if not self.amap_configured:
            issues.append(
                {
                    "level": "warning",
                    "code": "amap_not_configured",
                    "message": "未配置 AMAP_API_KEY，地图、路线和天气工具会返回显式失败，不会被模型改写为成功。",
                }
            )
        if not self.offline_demo and self.transport_provider == "mcp" and not self.transport_mcp_configured:
            issues.append(
                {
                    "level": "warning",
                    "code": "transport_mcp_not_configured",
                    "message": "TRANSPORT_PROVIDER=mcp 但未配置 TRIPMATE_MCP_URL；交通查询会显式失败。",
                }
            )
        return issues

    def public_config(self) -> dict[str, object]:
        return {
            "app_name": self.app_name,
            "auth_mode": self.auth_mode,
            "app_version": self.app_version,
            "offline_demo": self.offline_demo,
            "llm_configured": self.llm_configured,
            "llm_model": self.llm_model if self.llm_configured else "",
            "amap_configured": self.amap_configured,
            "unsplash_configured": bool(self.unsplash_access_key.get_secret_value().strip()),
            "hotel_quotes_provider": self.hotel_quotes_provider,
            "hotel_search_configured": self.hotel_search_configured,
            "transport_provider": self.effective_transport_provider,
            "embedding_provider": self.effective_embedding_provider,
            "embedding_configured": self.embedding_configured,
            "embedding_model": self.embedding_model if self.effective_embedding_provider == "siliconflow" else "hashing-crc32",
            "max_model_calls_per_run": self.max_model_calls_per_run,
            "max_validation_repairs": self.max_validation_repairs,
            "issues": self.config_issues(),
        }


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    get_settings.cache_clear()
