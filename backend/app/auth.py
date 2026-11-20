"""服务端身份边界：本地模式固定身份，部署模式接入已验证登录态的解析器。"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import Iterator


@dataclass(frozen=True)
class Actor:
    """可信服务端代码构造的身份；HTTP 正文、模型参数和工作区请求头不能构造它。"""

    user_id: str
    is_admin: bool = False

    def __post_init__(self) -> None:
        """身份使用稳定的小写内部 ID，避免与记忆分区的规范化规则产生别名。"""
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,63}", self.user_id):
            raise ValueError("Actor.user_id 必须是 1–64 位小写内部用户 ID")


_actor: ContextVar[Actor] = ContextVar("verified_actor", default=Actor("local_user"))


def current_actor() -> Actor:
    """读取请求绑定的身份；无 HTTP 上下文的本地 CLI 默认 local_user。"""
    return _actor.get()


@contextmanager
def actor_scope(actor: Actor) -> Iterator[Actor]:
    """将已验证身份传递到同步服务及 LangGraph 节点，退出时恢复调用者上下文。"""
    token = _actor.set(actor)
    try:
        yield actor
    finally:
        _actor.reset(token)
