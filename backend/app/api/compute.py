"""计算执行接口（模型生成的表达式 / 代码）。

为什么单独一个路由而不是塞进聊天流：
  * 聊天是 SSE 流式、有对话历史；计算是一次性、有硬超时的同步语义。混在一起会让超时
    与断流语义纠缠（谁先中断？前端拿到半截怎么办？）。
  * 单独接口可以被别的调用方复用：表单里的公式校验、批处理的数值重算、后续接 agent 的
    tool_calling 都直接打这里。

安全口径：
  * 登录才能调（get_current_user）；
  * 每用户滑动窗口限流（防止有人拿它当免费算力）；
  * 每一次调用都落审计（谁、跑了什么、走哪条路径、耗时、是否被拦）；
  * 真正的隔离在 app/compute/executor.py，这里只做鉴权、限流、审计与错误翻译。
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field

from ..audit import record as audit_record
from ..compute import service as compute_service
from ..config import settings
from ..ratelimit import SlidingWindowLimiter
from ..security import get_current_user

router = APIRouter(prefix="/api/compute", tags=["compute"])

# 与登录限流同一套滑动窗口：单 worker 进程内计数已够（见 ratelimit.py 顶部说明）
_limiter = SlidingWindowLimiter(settings.compute_rate_limit, settings.compute_rate_window_seconds)


class ComputeIn(BaseModel):
    code: str = Field(min_length=1, max_length=32000)
    data: Any = None
    mode: Literal["auto", "expr", "code"] = "auto"
    timeout_ms: int | None = Field(default=None, ge=100, le=30000)


@router.get("/limits")
async def compute_limits(user: dict = Depends(get_current_user)) -> dict:
    return compute_service.limits()


@router.get("/health")
async def compute_health(user: dict = Depends(get_current_user)) -> dict:
    return compute_service.sandbox_status()


@router.post("/run")
async def run(
    payload: ComputeIn,
    request: Request,
    user: dict = Depends(get_current_user),
) -> dict:
    key = str(user.get("id") or user.get("email") or "anon")
    retry_after = _limiter.retry_after(key)
    if retry_after:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=f"计算接口调用过于频繁，请 {retry_after} 秒后重试",
            headers={"Retry-After": str(retry_after)},
        )
    _limiter.hit(key)

    try:
        result = await compute_service.compute(
            code=payload.code,
            data=payload.data,
            mode=payload.mode,
            timeout_ms=payload.timeout_ms,
        )
    except compute_service.ComputeUnavailable as exc:
        await audit_record(
            request.app.state.pool,
            action="compute.run",
            request=request,
            actor=user,
            target_type="compute",
            detail={"mode": payload.mode, "error": "unavailable"},
            ok=False,
        )
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"代码执行不可用：{exc}",
        ) from exc
    except ValueError as exc:
        await audit_record(
            request.app.state.pool,
            action="compute.run",
            request=request,
            actor=user,
            target_type="compute",
            detail={"mode": payload.mode, "error": "invalid"},
            ok=False,
        )
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    await audit_record(
        request.app.state.pool,
        action="compute.run",
        request=request,
        actor=user,
        target_type="compute",
        detail={
            "mode": payload.mode,
            # 不落整段代码（可能很长/含业务数据），只留前 200 字与摘要供事后回溯
            "code_head": payload.code[:200],
            "code_len": len(payload.code),
            "path": result.get("path"),
            "exit_code": result.get("exit_code"),
            "duration_ms": result.get("duration_ms"),
            "timed_out": result.get("timed_out"),
            "violations": len(result.get("violations") or []),
        },
        ok=not result.get("violations"),
    )
    return result
