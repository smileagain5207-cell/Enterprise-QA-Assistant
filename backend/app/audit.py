"""审计日志写入。

设计取舍：
  * 用应用层显式调用，而不是数据库触发器 —— 只有应用层知道「语义」（这是登录失败、
    这是越权尝试、这是删除），触发器只能看到行变化。
  * 写入失败绝不影响主流程（审计是旁路）：内部吞掉异常并记 warning，
    否则一次日志表故障会让整个系统不可用。
  * 不记录密码、token、文件内容；detail 只放必要的业务字段。
"""

from __future__ import annotations

import json
import logging
from typing import Any

import asyncpg
from fastapi import Request

from .errors import request_id_of

log = logging.getLogger(__name__)


def client_ip(request: Request | None) -> str:
    if request is None or request.client is None:
        return ""
    return request.client.host or ""


async def record(
    pool: asyncpg.Pool,
    *,
    action: str,
    request: Request | None = None,
    actor: dict | None = None,
    target_type: str = "",
    target_id: Any = "",
    detail: dict | None = None,
    ok: bool = True,
) -> None:
    """写一条审计日志。任何异常都不向外抛。"""
    try:
        rid = request_id_of(request) if request is not None else ""
        await pool.execute(
            """
            INSERT INTO audit_logs
                (actor_id, actor_email, action, target_type, target_id, detail, ip, request_id, ok)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7, $8, $9)
            """,
            (actor or {}).get("id"),
            (actor or {}).get("email", ""),
            action,
            target_type,
            str(target_id or ""),
            json.dumps(detail or {}, ensure_ascii=False, default=str),
            client_ip(request),
            rid,
            ok,
        )
    except Exception as exc:  # noqa: BLE001
        # 审计失败不能影响业务：只告警
        log.warning("审计日志写入失败（action=%s）：%s", action, str(exc).splitlines()[0])
