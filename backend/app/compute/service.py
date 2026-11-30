"""两级计算的编排层：先表达式，再容器。

对外只有一个入口 `compute()`，调用方不需要知道内部走的是哪一级 ——
但返回里会明确写 `path`（expr / sandbox）与耗时，让「用了什么」可观测、可审计、可讲清楚。

失败语义：
  * 表达式不是纯算术 → 自动降级到容器（mode=auto）；mode=expr 时返回 400 语义的 ValueError
  * 静态策略命中 → 直接拒绝，一次容器都不启动（duration_ms = 0）
  * Docker 不可用 → ComputeUnavailable，由 API 层翻译成 503
  * 超时 / OOM → 正常返回结果对象，带 timed_out / oom_killed 标记（这是业务结果，不是异常）
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any, Literal

from ..config import settings
from ..metrics import COMPUTE_LATENCY, COMPUTE_RUNS
from .executor import CodeResult, SandboxExecutor, SandboxUnavailable
from .expr import ExpressionRejected, evaluate_expression
from .policy import check_code

log = logging.getLogger(__name__)

Mode = Literal["auto", "expr", "code"]

_sandbox: SandboxExecutor | None = None
_semaphore: asyncio.Semaphore | None = None


class ComputeUnavailable(RuntimeError):
    """代码执行不可用（未启用 / Docker 不在 / 镜像拉不到）。"""


def _sem() -> asyncio.Semaphore:
    global _semaphore
    if _semaphore is None:
        _semaphore = asyncio.Semaphore(max(1, settings.compute_max_concurrency))
    return _semaphore


def get_sandbox() -> SandboxExecutor:
    """懒加载单例；Docker 不可用时抛 ComputeUnavailable。"""
    global _sandbox
    if not settings.compute_enabled:
        raise ComputeUnavailable("代码执行未启用（COMPUTE_ENABLED=false）")
    if _sandbox is None:
        try:
            _sandbox = SandboxExecutor()
            _sandbox.ensure_image()
        except SandboxUnavailable as exc:
            raise ComputeUnavailable(str(exc)) from exc
    return _sandbox


def sandbox_status() -> dict:
    """健康检查用：不抛异常，只报告状态。"""
    if not settings.compute_enabled:
        return {"enabled": False, "ok": False, "detail": "COMPUTE_ENABLED=false"}
    try:
        ex = get_sandbox()
    except ComputeUnavailable as exc:
        return {"enabled": True, "ok": False, "detail": str(exc)}
    return {"enabled": True, "ok": True, "image": ex.image, "runtime": ex.runtime or "runc"}


def limits() -> dict:
    return {
        "enabled": settings.compute_enabled,
        "paths": ["expr", "sandbox"],
        "expression": {"max_chars": 2000},
        "sandbox": {
            "image": settings.compute_sandbox_image,
            "runtime": settings.compute_sandbox_runtime or "runc",
            "memory_mb": settings.compute_memory_mb,
            "nano_cpus": settings.compute_nano_cpus,
            "pids_limit": settings.compute_pids_limit,
            "timeout_ms_default": settings.compute_default_timeout_ms,
            "timeout_ms_max": settings.compute_max_timeout_ms,
            "max_code_bytes": settings.compute_max_code_bytes,
            "max_stdout_bytes": settings.compute_max_stdout_bytes,
            "network": "none",
            "rootfs": "read-only",
            "user": "65534:65534",
        },
        "rate_limit": {
            "per_user_per_window": settings.compute_rate_limit,
            "window_seconds": settings.compute_rate_window_seconds,
            "max_concurrency": settings.compute_max_concurrency,
        },
    }


async def compute(
    *,
    code: str,
    data: Any = None,
    mode: Mode = "auto",
    timeout_ms: int | None = None,
) -> dict:
    """执行一段（可能由模型生成的）表达式或代码。

    返回结构：
        {"path": "expr"|"sandbox", "value": <表达式结果，仅 expr>,
         "stdout", "stderr", "exit_code", "duration_ms", "timed_out", "oom_killed",
         "violations": [...]}
    """
    text = (code or "").strip()
    if not text:
        raise ValueError("code 不能为空")
    if len(text.encode()) > settings.compute_max_code_bytes:
        raise ValueError(f"代码超过 {settings.compute_max_code_bytes} 字节上限")

    # ---- 第一级：纯算术表达式（不起容器）----
    if mode in ("auto", "expr"):
        try:
            value = evaluate_expression(text)
        except ExpressionRejected as exc:
            if mode == "expr":
                COMPUTE_RUNS.labels(path="expr", result="rejected").inc()
                raise ValueError(f"不是纯算术表达式：{exc}") from exc
        else:
            COMPUTE_RUNS.labels(path="expr", result="ok").inc()
            COMPUTE_LATENCY.labels(path="expr").observe(0.0)
            return {
                "path": "expr",
                "value": value,
                "stdout": "",
                "stderr": "",
                "exit_code": 0,
                "duration_ms": 0,
                "timed_out": False,
                "oom_killed": False,
                "violations": [],
            }

    # ---- 第二级：容器隔离执行 ----
    violations = check_code(text)
    if violations:
        COMPUTE_RUNS.labels(path="sandbox", result="blocked").inc()
        return {
            "path": "sandbox",
            "stdout": "",
            "stderr": "; ".join(f"L{v.line} {v.rule}: {v.detail}" for v in violations),
            "exit_code": None,
            "duration_ms": 0,
            "timed_out": False,
            "oom_killed": False,
            "violations": [v.as_dict() for v in violations],
        }

    executor = get_sandbox()
    async with _sem():
        result: CodeResult = await asyncio.to_thread(
            executor.run, text, data=data, timeout_ms=timeout_ms
        )

    labels = {"path": "sandbox",
              "result": "timeout" if result.timed_out else ("oom" if result.oom_killed else "ok")}
    COMPUTE_RUNS.labels(**labels).inc()
    COMPUTE_LATENCY.labels(path="sandbox").observe(result.duration_ms / 1000)

    payload = result.as_dict()
    payload.update({"path": "sandbox", "violations": []})
    log.info(
        "compute path=sandbox exit=%s %sms timeout=%s oom=%s",
        result.exit_code, result.duration_ms, result.timed_out, result.oom_killed,
    )
    return payload
