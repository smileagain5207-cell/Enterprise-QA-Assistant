"""统一错误出口：request_id + 对外安全文案。

原则：
  * `str(exc)` 永远不进响应体（可能含 SQL、内网地址、上游 API 返回体、文件路径）。
  * 完整堆栈只进服务器日志，日志里带 request_id，用户报编号即可定位。
  * 业务异常（UploadError 等）本身就是给人看的，由各接口自行返回，不走这里。
"""

from __future__ import annotations

import logging
import uuid
from contextvars import ContextVar

from fastapi import Request

log = logging.getLogger(__name__)

_request_id: ContextVar[str] = ContextVar("request_id", default="-")

REQUEST_ID_HEADER = "X-Request-ID"

# 对外统一文案：不含任何内部细节
INTERNAL_ERROR_MESSAGE = "服务器内部错误，请稍后重试"


def new_request_id() -> str:
    return uuid.uuid4().hex[:12]


def set_request_id(value: str) -> None:
    _request_id.set(value)


def get_request_id() -> str:
    return _request_id.get()


def request_id_of(request: Request) -> str:
    """优先取中间件挂到 request.state 上的值。"""
    return getattr(request.state, "request_id", None) or get_request_id()


def public_message(exc: BaseException | None = None) -> str:
    """把任意异常转成可安全外发的一句话。

    目前策略是「一律固定文案」：宁可信息少，也不冒泄漏风险。
    需要更多上下文时看日志里的 request_id。
    """
    return INTERNAL_ERROR_MESSAGE


def log_exception(exc: BaseException, request: Request | None = None, extra: str = "") -> str:
    """记录完整异常并返回 request_id。"""
    rid = request_id_of(request) if request is not None else get_request_id()
    where = ""
    if request is not None:
        where = f" {request.method} {request.url.path}"
    log.exception("[%s] 未捕获异常%s%s", rid, where, f" {extra}" if extra else "")
    return rid
