"""分析型问答：计划 → 执行 → 综合。

与 `rag/agent.py` 的分工：
    agent.py  —— 单步工具循环（模型每轮决定调什么），适合「一问一算」；
    analyst.py —— 先出显式 DAG 再执行，适合「联合检索 + 聚合 + 计算」这类分析型问题。
两种路径共用同一套工具与权限，只是编排方式不同：前者灵活、后者可控（能并行、能缓存、
能在执行前做成本预估）。
"""

from __future__ import annotations

import logging
import re
import uuid
from collections.abc import AsyncIterator, Callable

from ..acl import visibility_sql
from ..compute.tool import adispatch
from ..config import settings
from .dag import ExecContext, run_plan, summarize_for_prompt
from .generate import build_messages as build_chat_messages
from .generate import stream_answer

log = logging.getLogger(__name__)

# 触发 DAG 路径的问题特征：多步、聚合、需要联合多个来源
ANALYTIC_RE = re.compile(
    r"合计|总共|一共|总计|求和|加起来|平均|最低|最高|最贵|最便宜|排名|对比|分别|各自|"
    r"以及|并且|同时|汇总|统计"
)


def looks_analytic(question: str) -> bool:
    return bool(ANALYTIC_RE.search(question)) or len(question) > 80


async def visible_doc_ids(pool, user: dict, limit: int = 500) -> list[uuid.UUID]:
    """当前用户可见文档 id（三档可见性），作为所有检索/查询步骤的数据域。"""
    cond = visibility_sql("$1", "$2", "$3", prefix="d")
    rows = await pool.fetch(
        f"SELECT d.id FROM documents d WHERE {cond} AND d.deleted_at IS NULL LIMIT ${4}",
        user["role"] == "admin",
        user["id"],
        user.get("department"),
        limit,
    )
    return [r["id"] for r in rows]


def _search_fn(pool, user: dict) -> Callable:
    from .search import hybrid_search

    async def _search(query: str, top_k: int):
        return await hybrid_search(query, top_k, user=user, filters=None)

    return _search


async def answer_with_plan(
    question: str,
    history: list[dict] | None,
    *,
    pool,
    user: dict,
    rate_dispatcher: Callable | None,
    on_usage: Callable[[dict], None] | None = None,
) -> AsyncIterator[dict]:
    """产出事件：plan / step_done / token / citations / warning。

    失败语义：规划失败 → 单步检索；某步失败 → 依赖它的步骤 skipped，其余继续；
    全部失败 → 用原始问题做一次普通检索兜底，绝不返回空白。
    """
    from .planner import make_plan

    doc_ids = await visible_doc_ids(pool, user)
    plan = await make_plan(question, context_chars=len(question) * 2, history=history)
    yield {"type": "plan", **plan.to_dict()}

    async def _compute(_name: str, args):
        if isinstance(args, dict):
            args = dict(args)
        return await adispatch("run_compute", args)

    async def _rate(args):
        if rate_dispatcher is None:
            return {"error": "unavailable", "detail": "本次没有可用的结构化运价表"}
        return await rate_dispatcher("query_rate_table", args)

    ctx = ExecContext(
        question=question,
        doc_ids=doc_ids,
        search=_search_fn(pool, user),
        rate_query=_rate,
        compute=_compute,
    )
    report = await run_plan(plan, ctx)
    for res in report.results:
        yield {
            "type": "step_done",
            "id": res.step_id,
            "tool": res.tool,
            "ok": res.ok,
            "cached": res.cached,
            "duration_ms": res.duration_ms,
            "error": res.error,
        }

    rows = report.citations
    if not rows:
        # 兜底：计划里没有检索步骤或检索全失败 → 直接查一次
        rows = await ctx.search(question, settings.top_k_final)
        report.notes.append("计划未产出检索结果，已按原问题补检一次")

    if not rows:
        from .generate import no_context_answer

        text = no_context_answer()
        yield {"type": "token", "t": text}
        return

    from .search import build_citations

    citations = build_citations(rows)
    yield {"type": "citations", "items": citations}

    summary = summarize_for_prompt(report)
    notes = ([f"计划步骤执行摘要：\n{summary}"] if summary else []) + report.notes
    messages = build_chat_messages(question, rows, history, extra_notes=notes)

    async for piece in stream_answer(messages, on_usage=on_usage):
        yield {"type": "token", "t": piece}

    if report.cache_hits:
        yield {"type": "warning", "code": "cache_hit", "message": f"{report.cache_hits} 个步骤命中缓存"}
    for note in report.notes:
        yield {"type": "warning", "code": "plan_note", "message": note}
