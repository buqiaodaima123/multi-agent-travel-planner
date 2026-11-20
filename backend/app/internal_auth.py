"""Java 业务服务调用 Python Agent 服务时的内部身份边界。

浏览器不直接访问 /internal 前缀；Java 用自己的密钥（Spring Session 之后是登录态）
确认用户身份，再以共享密钥对一次内部请求签名：

    canonical = v1 \n METHOD \n path?query \n timestamp \n sha256(body)
    signature = hex(HMAC-SHA256(secret, canonical))

Python 验签通过后才构造 Actor。user_id 只来自签名覆盖的请求头，请求正文里的
actorId 仅用于一致性校验，不能凭它获得身份。这样 Python 侧所有 current_actor()
调用（旅行归属、记忆分区、资料权限）都自动跟随 Java 认定的用户，不需要改动
存储层和工作流。
"""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import Awaitable, Callable

from fastapi import Request

from app.auth import Actor
from app.errors import AppError

ACTOR_HEADER = "x-internal-actor"
TIMESTAMP_HEADER = "x-internal-timestamp"
SIGNATURE_HEADER = "x-internal-signature"
SIGNATURE_VERSION = "v1"
# 允许前后 5 分钟时钟偏差；重放窗口靠时间戳收敛，重复请求由 run_id 幂等处理。
MAX_CLOCK_SKEW_SECONDS = 300


def canonical_request(method: str, target: str, timestamp: str, body: bytes) -> str:
    """签名覆盖方法、路径（含查询串）、时间戳和正文摘要。

    正文摘要单独计算，避免把请求体整体拼进待签字符串，也保证任何字段改动都会验签失败。
    """
    digest = hashlib.sha256(body).hexdigest()
    return "\n".join((SIGNATURE_VERSION, method.upper(), target, timestamp, digest))


def sign_request(secret: str, method: str, target: str, timestamp: str, body: bytes = b"") -> str:
    """与 Java 侧 InternalSignature 保持一致的签名实现，供测试和调试复用。"""
    message = canonical_request(method, target, timestamp, body).encode("utf-8")
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def _unauthenticated(message: str) -> AppError:
    return AppError(message, code="unauthenticated", status_code=401)


def verify_request(secret: str, request: Request, body: bytes) -> Actor:
    """校验签名并返回签名保护下的身份；失败一律 401，不返回差异细节。"""
    if not secret.strip():
        raise AppError("内部调用密钥未配置", code="configuration_required", status_code=409)
    actor_id = (request.headers.get(ACTOR_HEADER) or "").strip()
    timestamp = (request.headers.get(TIMESTAMP_HEADER) or "").strip()
    signature = (request.headers.get(SIGNATURE_HEADER) or "").strip().lower()
    if not (actor_id and timestamp and signature):
        raise _unauthenticated("缺少内部调用签名")
    try:
        issued_at = int(timestamp)
    except ValueError:
        raise _unauthenticated("内部调用时间戳不合法") from None
    if abs(time.time() - issued_at) > MAX_CLOCK_SKEW_SECONDS:
        raise _unauthenticated("内部调用已过期")
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    expected = sign_request(secret, request.method, target, timestamp, body)
    if not hmac.compare_digest(expected, signature):
        raise _unauthenticated("内部调用签名不匹配")
    try:
        return Actor(actor_id)
    except ValueError:
        raise _unauthenticated("内部调用身份不合法") from None


def build_actor_resolver(secret: str) -> Callable[[Request], Awaitable[Actor]]:
    """装配到 create_app 的解析器。

    中间件在解析路由之前调用它，因此这里主动读取正文：Starlette 会缓存结果，
    后续端点再取 body 时不会因为流已被消费而读到空内容。
    """

    async def resolve(request: Request) -> Actor:
        body = await request.body()
        return verify_request(secret, request, body)

    return resolve
