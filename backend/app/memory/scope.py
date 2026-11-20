"""工作区（记忆所有者）的请求级作用域。

为什么需要它：记忆的 owner 之前是 `MemoryService` 的构造参数，而工作流在进程启动时
只构造一次服务，导致"所有请求共享同一个 owner"。多工作区时这会串数据，而把 owner
放进每个方法签名又会污染整条调用链。

这里用 `ContextVar` 保存当前请求的工作区标识：HTTP 中间件按 `X-Workspace-Id` 头设置，
服务层在每次读写时读取。注意：**这不是鉴权**，它只做分区。真正的身份校验需要接入
登录态，本版明确不做，接口文档与 README 都标注为"本地单用户工作区"。
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

DEFAULT_OWNER = "local_user"
OWNER_HEADER = "x-workspace-id"

# 只接受小写字母/数字/下划线/连字符，长度 1-64：既避免注入到 SQL 参数之外的地方，
# 也让"误把邮箱或任意字符串当工作区名"这类输入退化为默认工作区。
_OWNER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

_current_owner: ContextVar[str] = ContextVar("memory_owner", default=DEFAULT_OWNER)


def normalize_owner(raw: str | None) -> str:
    """把请求头里的原始值收敛成合法工作区名；非法值不报错，退回默认工作区。"""
    candidate = (raw or "").strip().lower()
    return candidate if _OWNER_RE.fullmatch(candidate) else DEFAULT_OWNER


def current_owner() -> str:
    """读取当前请求绑定的工作区；无请求上下文时返回默认工作区（CLI/测试可用）。"""
    return _current_owner.get()


def reset_owner() -> None:
    """显式恢复默认工作区；测试隔离与长驻线程收尾时使用。"""
    _current_owner.set(DEFAULT_OWNER)


@contextmanager
def owner_scope(owner: str | None) -> Iterator[str]:
    """在给定代码块内切换工作区；退出时恢复，避免线程池复用导致串数据。"""
    resolved = normalize_owner(owner)
    token = _current_owner.set(resolved)
    try:
        yield resolved
    finally:
        _current_owner.reset(token)
