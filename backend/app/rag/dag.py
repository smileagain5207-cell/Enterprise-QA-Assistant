"""执行 DAG 计划：并行、缓存、重试、局部降级。

三条硬约束（和 planner 的白名单是一体的）：
  1. **数据范围**：检索类步骤只能查本次请求允许的 doc_ids（已过三档可见性）。
  2. **缓存**：key = 工具 + 规范化参数 + 数据范围签名。同一请求内相同步骤不重复跑；
     跨请求复用受 TTL 约束（默认 300s），文档增删会通过检索侧失效。
  3. **失败隔离**：单步失败不影响无关分支；依赖它的后续步骤标记 skipped，
     并把原因写进 notes 供前端展示。Plan 本身不重排（避免二次烧钱），
     只有「整层失败」才退回单步检索。
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
import logging
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from ..config import settings
from .planner import Plan, PlanRejected, PlanStep, parallel_groups

log = logging.getLogger(__name__)


@dataclass
class StepResult:
    step_id: str
    tool: str
    ok: bool
    payload: Any = None
    error: str = ""
    duration_ms: int = 0
    cached: bool = False


@dataclass
class ExecutionReport:
    results: list[StepResult] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    citations: list[dict] = field(default_factory=list)
    cache_hits: int = 0
    duration_ms: int = 0

    @property
    def failed(self) -> list[StepResult]:
        return [r for r in self.results if not r.ok]

    def by_id(self, step_id: str) -> StepResult | None:
        for r in self.results:
            if r.step_id == step_id:
                return r
        return None


class StepCache:
    """极简 TTL 缓存（进程内）。持锁操作，避免并发步骤重复写。"""

    def __init__(self, ttl: int | None = None) -> None:
        self._ttl = ttl if ttl is not None else settings.agent_cache_ttl
        self._data: dict[str, tuple[float, Any]] = {}
        self._lock = asyncio.Lock()

    def _key(self, tool: str, args: dict, scope: str) -> str:
        raw = json.dumps({"tool": tool, "args": args, "scope": scope}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    async def get(self, tool: str, args: dict, scope: str) -> Any | None:
        if self._ttl <= 0:
            return None
        key = self._key(tool, args, scope)
        async with self._lock:
            item = self._data.get(key)
            if not item:
                return None
            stored_at, value = item
            if time.monotonic() - stored_at > self._ttl:
                self._data.pop(key, None)
                return None
            return value

    async def set(self, tool: str, args: dict, scope: str, value: Any) -> None:
        if self._ttl <= 0:
            return
        key = self._key(tool, args, scope)
        async with self._lock:
            self._data[key] = (time.monotonic(), value)


STEP_CACHE = StepCache()


@dataclass
class ExecContext:
    """执行上下文：把「谁能查什么」和「怎么执行」都收在这里。"""

    question: str
    doc_ids: list[uuid.UUID]
    search: Callable[[str, int], Any]           # (query, top_k) -> rows
    rate_query: Callable[[Any], Any]            # (args) -> dict
    compute: Callable[[str, Any], Any]          # (name, args) -> dict
    cache: StepCache = field(default_factory=lambda: STEP_CACHE)

    @property
    def scope(self) -> str:
        return ",".join(sorted(str(d) for d in self.doc_ids))


async def _run_one(step: PlanStep, ctx: ExecContext, deps: dict[str, StepResult]) -> StepResult:
    started = time.perf_counter()

    # 依赖没成功 → 直接跳过，不去猜
    for dep in step.depends_on:
        parent = deps.get(dep)
        if parent is None or not parent.ok:
            return StepResult(
                step_id=step.id, tool=step.tool, ok=False,
                error=f"依赖步骤 {dep} 未成功，跳过",
                duration_ms=int((time.perf_counter() - started) * 1000),
            )

    args = dict(step.args)
    # 依赖步骤的产出可以注入：{ "from_step": "s1", "path": "rows" } 这类约定太重，
    # 这里只支持一个高频场景：检索结果的 query 补全（后续步骤需要上一段文本时）
    if step.depends_on and step.tool in ("run_compute", "query_rate_table"):
        parent = deps.get(step.depends_on[0])
        if parent and parent.ok and isinstance(parent.payload, list) and parent.payload:
            args.setdefault("_context", parent.payload)

    cached = await ctx.cache.get(step.tool, {k: v for k, v in args.items() if not k.startswith("_")}, ctx.scope)
    if cached is not None:
        return StepResult(
            step_id=step.id, tool=step.tool, ok=True, payload=cached, cached=True,
            duration_ms=int((time.perf_counter() - started) * 1000),
        )

    attempt = 0
    last_error = ""
    while attempt < max(1, settings.agent_step_retry):
        attempt += 1
        try:
            if step.tool == "search_docs":
                payload = ctx.search(str(args.get("query") or ctx.question),
                                     int(args.get("top_k") or settings.top_k_final))
            elif step.tool == "query_rate_table":
                payload = ctx.rate_query(args)
            elif step.tool == "run_compute":
                payload = ctx.compute("run_compute", args)
            else:  # 白名单已在 planner 拦住，这里兜底
                raise PlanRejected(f"未知工具 {step.tool}")
            # 工具实现可能是同步也可能是异步，统一在这里 await
            if inspect.isawaitable(payload):
                payload = await payload
            await ctx.cache.set(step.tool, {k: v for k, v in args.items() if not k.startswith("_")},
                                ctx.scope, payload)
            return StepResult(
                step_id=step.id, tool=step.tool, ok=True, payload=payload,
                duration_ms=int((time.perf_counter() - started) * 1000),
            )
        except Exception as exc:  # noqa: BLE001
            last_error = str(exc)[:200]
            log.warning("步骤 %s(%s) 第 %d 次失败：%s", step.id, step.tool, attempt, last_error)
            if attempt < max(1, settings.agent_step_retry):
                await asyncio.sleep(0.3 * attempt)

    return StepResult(
        step_id=step.id, tool=step.tool, ok=False, error=last_error,
        duration_ms=int((time.perf_counter() - started) * 1000),
    )


async def run_plan(plan: Plan, ctx: ExecContext) -> ExecutionReport:
    """按依赖分层执行；同层并行。"""
    started = time.perf_counter()
    report = ExecutionReport()
    results: dict[str, StepResult] = {}

    for layer in parallel_groups(plan):
        layer_results = await asyncio.gather(*(_run_one(step, ctx, results) for step in layer))
        for res in layer_results:
            results[res.step_id] = res
            report.results.append(res)
            if res.cached:
                report.cache_hits += 1
            if not res.ok:
                report.notes.append(f"步骤 {res.step_id}({res.tool}) 失败：{res.error}")

    # 汇总引用：检索步骤返回的行 → 引用列表
    seen: set[str] = set()
    for res in report.results:
        if res.tool != "search_docs" or not res.ok or not isinstance(res.payload, list):
            continue
        for row in res.payload:
            chunk_id = str(row.get("id") or "")
            if chunk_id and chunk_id not in seen:
                seen.add(chunk_id)
                report.citations.append(row)

    report.duration_ms = int((time.perf_counter() - started) * 1000)
    if len(report.failed) == len(report.results) and report.results:
        report.notes.append("全部步骤失败，退回单步检索")
    return report


def summarize_for_prompt(report: ExecutionReport, *, max_chars: int = 2600) -> str:
    """把执行结果压成给模型的「事实块」。只给结论，不给原始大段文本。"""
    lines: list[str] = []
    for res in report.results:
        if not res.ok:
            lines.append(f"[{res.step_id}/{res.tool}] 失败：{res.error}")
            continue
        if res.tool == "query_rate_table" and isinstance(res.payload, dict):
            payload = res.payload
            stdout = payload.get("stdout") or ""
            if stdout:
                lines.append(f"[{res.step_id}/sql] {stdout[:600]}")
            else:
                lines.append(f"[{res.step_id}/sql] 无数据或错误：{payload.get('detail') or payload.get('error')}")
        elif res.tool == "run_compute" and isinstance(res.payload, dict):
            value = res.payload.get("value")
            stdout = (res.payload.get("stdout") or "").strip()
            lines.append(f"[{res.step_id}/compute] value={value} stdout={stdout[:300]}")
        elif res.tool == "search_docs" and isinstance(res.payload, list):
            lines.append(f"[{res.step_id}/search] 命中 {len(res.payload)} 段")
    text = "\n".join(lines)
    return text[:max_chars]
