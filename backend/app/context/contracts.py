"""服务端上下文契约：元数据由构建器产生，不能从资料正文解析权限或优先级。"""

from dataclasses import dataclass, field
from typing import Any

from app.errors import AppError


class ContextError(AppError):
    """上下文错误必须中止相应模型任务，不能被核验/评审的普通降级掩盖。"""

    code = "context_input_overflow"
    status_code = 422


@dataclass(frozen=True)
class Budget:
    """输入、输出与安全余量独立；模型上限是提供方容量，不是填满的目标。"""

    window: int
    provider_output_limit: int
    input_limit: int
    output_reserve: int
    safety_margin: int
    binding: str
    capacity_source: str


@dataclass(frozen=True)
class ContextPacket:
    """完整信息单元及服务端策略；历史允许结构化摘要，禁止字符串截断业务字段。"""

    path: tuple
    value: Any
    category: str
    roles: tuple[str, ...]
    required: bool
    may_omit: bool
    may_summarize: bool = False
    source: str = "server_task"
    resource_id: str | None = None
    version: int | None = None
    scope: str | None = None
    validity: str = "current_task"
    count_method: str = "conservative_bytes"
    estimated_tokens: int = 0


@dataclass
class PreparedContext:
    """一次性组装产物；发送器必须发送这里的消息，并对真实 HTTP 请求再检查。"""

    messages: list[dict]
    body: dict
    budget: Budget
    packets: list[ContextPacket]
    payload: dict
    stats: dict = field(default_factory=dict)
