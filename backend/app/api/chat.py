"""问答（SSE 流式）与历史会话。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..audit import record as audit_record
from ..config import settings
from ..errors import public_message, request_id_of
from ..metrics import LLM_TOKENS
from ..rag.agent import answer_stream, tool_audit_detail
from ..rag.analyst import answer_with_plan, looks_analytic
from ..rag.citecheck import check_refs
from ..rag.generate import no_context_answer, rewrite_query
from ..rag.search import build_citations, hybrid_search
from ..security import get_current_user

router = APIRouter(prefix="/api", tags=["chat"])
log = logging.getLogger(__name__)


class ChatIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)
    # 检索缩小条件（可选）：只在这几篇文档 / 这几种格式 / 这个部门内检索
    doc_ids: list[uuid.UUID] | None = Field(default=None, max_length=50)
    doc_ext: list[str] | None = Field(default=None, max_length=10)
    department: str | None = Field(default=None, max_length=64)

    def filters(self) -> dict | None:
        f: dict = {}
        if self.doc_ids:
            f["doc_ids"] = [str(x) for x in self.doc_ids]
        if self.doc_ext:
            f["doc_ext"] = self.doc_ext
        if self.department:
            f["department"] = self.department
        return f or None


def _sse(event: str, data) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


async def _with_heartbeat(source: AsyncIterator[str], interval: float) -> AsyncIterator[str]:
    """给异步流加心跳：外部流 N 秒不出东西就发一条 SSE 注释行。

    为什么用 `asyncio.wait` 而不是 `wait_for`：
    `asyncio.wait_for` 超时会 **cancel** 内部协程，而被取消的 `anext()` 
    会把生成器直接关掉，后面再也拿不到 token（流断）。`wait` 超时不会取消，
    把未完成的 task 留着下一轮继续等，才能做到「只插入心跳、不影响取数」。

    为什么发注释行（`: ping`）而不是命名事件：
    EventSource 不会把注释行交给业务代码，前端无需处理，纯粹用于保活。
    """
    it = source.__aiter__()
    pending: asyncio.Future | None = None
    while True:
        if pending is None:
            pending = asyncio.ensure_future(anext(it))
        done, _ = await asyncio.wait({pending}, timeout=interval)
        if not done:
            yield ": ping\n\n"
            continue
        try:
            item = pending.result()
        except StopAsyncIteration:
            break
        finally:
            pending = None
        yield item


async def _history(pool, conversation_id: uuid.UUID, limit: int = 6) -> list[dict]:
    rows = await pool.fetch(
        "SELECT role, content FROM messages WHERE conversation_id = $1 ORDER BY id DESC LIMIT $2",
        conversation_id,
        limit,
    )
    return [{"role": r["role"], "content": r["content"]} for r in reversed(rows)]


@router.post("/chat")
async def chat(payload: ChatIn, request: Request, user: dict = Depends(get_current_user)):
    pool = request.app.state.pool
    question = payload.question.strip()

    # 会话：不存在则创建
    conversation_id = payload.conversation_id
    if conversation_id is None:
        conversation_id = await pool.fetchval(
            "INSERT INTO conversations (user_id, title) VALUES ($1, $2) RETURNING id",
            user["id"],
            question[:40] or "新对话",
        )
    else:
        owned = await pool.fetchval(
            "SELECT 1 FROM conversations WHERE id = $1 AND user_id = $2", conversation_id, user["id"]
        )
        if not owned:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")

    history = await _history(pool, conversation_id)
    await pool.execute(
        "INSERT INTO messages (conversation_id, role, content) VALUES ($1, 'user', $2)",
        conversation_id,
        question,
    )
    # 审计：只记问题长度与会话，不记全文（知识库问答可能包含敏感内容）
    await audit_record(
        pool, action="chat", request=request, actor=user, target_type="conversation",
        target_id=conversation_id, detail={"question_chars": len(question)},
    )

    async def event_stream() -> AsyncIterator[str]:
        answer_parts: list[str] = []
        citations: list[dict] = []
        errored = False
        usage_seen: dict = {}

        def _on_usage(u: dict) -> None:
            usage_seen.update(u or {})

        def _cost_of(u: dict) -> float:
            pt = int(u.get("prompt_tokens") or 0)
            ct = int(u.get("completion_tokens") or 0)
            return round(
                pt / 1000 * settings.llm_price_prompt_per_1k
                + ct / 1000 * settings.llm_price_completion_per_1k,
                6,
            )
        try:
            yield _sse("meta", {"conversation_id": str(conversation_id)})

            import time as _time

            _t0 = _time.perf_counter()
            # 多轮指代改写：先把「那它呢」变成可检索的完整问题；失败自动降级为原问题
            search_query = await rewrite_query(question, history)
            rows = await hybrid_search(search_query, payload.top_k, user=user, filters=payload.filters())
            _elapsed_ms = int((_time.perf_counter() - _t0) * 1000)
            citations = build_citations(rows)
            yield _sse("citations", {"items": citations})

            # 检索日志（仅指标，不记问题原文）——用于算零命中率与调参
            try:
                await pool.execute(
                    "INSERT INTO search_logs (user_id, conversation_id, query_chars, fused_hits, "
                    "top_k_final, duration_ms, request_id) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                    user["id"], conversation_id, len(question), len(rows),
                    payload.top_k or settings.top_k_final, _elapsed_ms, request_id_of(request),
                )
            except Exception:  # noqa: BLE001
                log.warning("检索日志写入失败", exc_info=True)

            if not rows:
                text = no_context_answer()
                answer_parts.append(text)
                yield _sse("token", {"t": text})
            else:
                # 带工具生成：模型自己决定要不要调 run_compute 把数算准。
                # tool_start / tool_result 两个事件前端用来显示「正在计算 → 结果」，
                # 也用来向用户证明这个数字是算出来的，不是模型猜的。
                tool_calls: list[dict] = []

                def _on_tool(payload: dict) -> None:
                    tool_calls.append(payload)

                # 本次检索命中的文档里如果有结构化运价表，就把 SQL 工具一同给模型：
                # 聚合类问题走 SQL，比在文本片段里累加可靠。
                rate_tool, rate_dispatcher = await _rate_tool_for(pool, rows)
                prefetch: list[str] = []
                if rate_tool and _looks_like_aggregate(question):
                    prefetch = await _prefetch_rate_totals(rate_dispatcher)

                # 分析型问题走「显式计划 → 并行执行 → 综合」：能并行、能缓存、能预检。
                if settings.agent_dag_enabled and looks_analytic(question):
                    async for evt in answer_with_plan(
                        question,
                        history,
                        pool=pool,
                        user=user,
                        rate_dispatcher=rate_dispatcher,
                        on_usage=_on_usage,
                    ):
                        kind = evt.get("type")
                        if kind == "token":
                            answer_parts.append(evt["t"])
                            yield _sse("token", {"t": evt["t"]})
                        elif kind == "citations":
                            citations = evt["items"]
                            yield _sse("citations", {"items": citations})
                        elif kind == "plan":
                            yield _sse("plan", evt)
                        elif kind == "step_done":
                            yield _sse("step_done", evt)
                        elif kind == "warning":
                            yield _sse("warnings", {"code": evt.get("code"), "message": evt.get("message")})
                    check = check_refs("".join(answer_parts), len(citations))
                    if check["invalid"]:
                        log.warning("回答引用了不存在的编号 %s（共 %d 条资料）", check["invalid"], len(citations))
                        yield _sse("warnings", {"invalid_refs": check["invalid"], "n_citations": len(citations)})
                    yield _sse("done", {"conversation_id": str(conversation_id)})
                    return

                async for evt in answer_stream(
                    question, rows, history, on_usage=_on_usage, on_tool=_on_tool,
                    extra_tools=rate_tool, dispatchers=rate_dispatcher,
                    prefetch_notes=prefetch,
                ):
                    kind = evt.get("type")
                    if kind == "token":
                        answer_parts.append(evt["t"])
                        yield _sse("token", {"t": evt["t"]})
                    elif kind == "tool_start":
                        yield _sse("tool_start", {
                            "name": evt["name"], "args_preview": evt["args_preview"],
                            "round": evt["round"],
                        })
                    elif kind == "tool_result":
                        yield _sse("tool_result", {
                            "name": evt["name"], "path": evt["path"],
                            "duration_ms": evt["duration_ms"], "ok": evt["ok"],
                            "value": evt["value"], "stdout": evt["stdout"],
                            "error": evt["error"], "round": evt["round"],
                        })
                    elif kind == "warning":
                        yield _sse("warnings", {"code": evt.get("code"), "message": evt.get("message")})

                if tool_calls:
                    # 工具调用也进审计：谁在什么会话里让服务器跑了代码、跑了几次
                    try:
                        await audit_record(
                            pool, action="compute", request=request, actor=user,
                            target_type="conversation", target_id=conversation_id,
                            detail={
                                "source": "chat",
                                "calls": [tool_audit_detail(p) for p in tool_calls],
                            },
                        )
                    except Exception:  # noqa: BLE001
                        log.warning("工具调用审计失败", exc_info=True)

            # 引用编号校验：模型可能写出超出范围的 [7]（只有 6 条资料）。
            # 流式已发出的 token 改不了，但要把事实告诉前端并留下记录。
            check = check_refs("".join(answer_parts), len(citations))
            if check["invalid"]:
                log.warning(
                    "回答引用了不存在的编号 %s（共 %d 条资料）", check["invalid"], len(citations)
                )
                yield _sse("warnings", {"invalid_refs": check["invalid"], "n_citations": len(citations)})

            yield _sse("done", {"conversation_id": str(conversation_id)})

        except Exception as exc:  # noqa: BLE001
            errored = True
            rid = request_id_of(request)
            # 完整异常只进日志；SSE 里只发固定文案 + 请求编号
            log.exception("[%s] 问答失败", rid)
            yield _sse("error", {"message": public_message(exc), "request_id": rid})
        finally:
            answer = "".join(answer_parts).strip()
            # 用量落库（无论成败，只要拿到了 usage 就记；失败也消耗了上游额度）
            if usage_seen:
                try:
                    pt = int(usage_seen.get("prompt_tokens") or 0)
                    ct = int(usage_seen.get("completion_tokens") or 0)
                    total = int(usage_seen.get("total_tokens") or (pt + ct))
                    cost = _cost_of(usage_seen)
                    await pool.execute(
                        "INSERT INTO llm_usage (user_id, conversation_id, model, prompt_tokens, "
                        "completion_tokens, total_tokens, cost, currency, request_id) "
                        "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)",
                        user["id"], conversation_id, settings.llm_model, pt, ct, total, cost,
                        settings.llm_price_currency, request_id_of(request),
                    )
                    LLM_TOKENS.labels("prompt").inc(pt)
                    LLM_TOKENS.labels("completion").inc(ct)
                except Exception:  # noqa: BLE001
                    log.warning("LLM 用量落库失败", exc_info=True)
            if answer:
                try:
                    await pool.execute(
                        "INSERT INTO messages (conversation_id, role, content, citations) "
                        "VALUES ($1, 'assistant', $2, $3::jsonb)",
                        conversation_id,
                        answer,
                        json.dumps(citations if not errored else [], ensure_ascii=False),
                    )
                    await pool.execute(
                        "UPDATE conversations SET updated_at = now() WHERE id = $1", conversation_id
                    )
                except Exception:  # noqa: BLE001
                    log.exception("保存回答失败")

    headers = {
        "Cache-Control": "no-cache",
        "X-Accel-Buffering": "no",
        "Connection": "keep-alive",
    }
    return StreamingResponse(
        _with_heartbeat(event_stream(), settings.sse_heartbeat_seconds),
        media_type="text/event-stream",
        headers=headers,
    )


AGGREGATE_RE = re.compile(
    r"合计|总共|一共|总计|求和|加起来|累计|多少条|有几条|平均|最低|最高|最贵|最便宜|排名"
)

# 这几个箱型出现得多，预取全算一遍（没数据的会自动跳过）
COMMON_BOXES = ("20GP", "40GP", "40HQ")


def _looks_like_aggregate(question: str) -> bool:
    return bool(AGGREGATE_RE.search(question))


async def _prefetch_rate_totals(rate_dispatcher: dict) -> list[str]:
    """聚合类问题先把 SQL 结果拿到手，写进提示词。

    为什么要确定性预取，而不是指望模型自己调工具：
    实测问「所有运价表 20GP 合计」，因为检索片段里就有单份文件的「合计：5460」，
    模型直接拿它当答案了（真值 10920）。把 SQL 结果放在问题前面并声明“以此为准”后，
    这类错误就没了——不靠模型自觉，靠流程。
    """
    dispatcher = (rate_dispatcher or {}).get("query_rate_table")
    if dispatcher is None:
        return []
    notes: list[str] = []
    for box in COMMON_BOXES:
        try:
            result = await dispatcher("query_rate_table", {"action": "aggregate", "box": box})
        except Exception:  # noqa: BLE001
            continue
        if result.get("error"):
            continue
        payload = json.loads(result.get("stdout") or "{}")
        if not payload.get("count"):
            continue
        notes.append(
            f"{box}：共 {payload['count']} 条，合计 {payload['total']}，"
            f"最低 {payload['min']}，最高 {payload['max']}（来自结构化运价表 SQL 查询，跨全部命中文件）"
        )
    return notes


async def _rate_tool_for(pool, rows: list[dict]):
    """本次检索命中的文档里有没有结构化运价表？有则返回 (工具, 分派器)。

    只允许查「本次命中的文档」：doc_ids 来自已过 ACL 的检索结果，
    模型就算把参数换掉也查不到别人的报价。
    """
    from ..tables.tool import RATE_TOOL, run_rate_query

    doc_ids = [uuid.UUID(str(r["doc_id"])) for r in rows if r.get("doc_id")]
    if not doc_ids:
        return None, None
    try:
        exists = await pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM doc_tables WHERE doc_id = ANY($1::uuid[]))", doc_ids
        )
    except Exception:  # noqa: BLE001
        return None, None
    if not exists:
        return None, None

    async def _dispatch(_name: str, arguments) -> dict:
        return await run_rate_query(pool, doc_ids, arguments)

    return [RATE_TOOL], {"query_rate_table": _dispatch}


@router.get("/conversations")
async def list_conversations(request: Request, user: dict = Depends(get_current_user)) -> list[dict]:
    rows = await request.app.state.pool.fetch(
        "SELECT id, title, created_at, updated_at FROM conversations WHERE user_id = $1 "
        "ORDER BY updated_at DESC LIMIT 100",
        user["id"],
    )
    return [
        {
            "id": str(r["id"]),
            "title": r["title"],
            "created_at": r["created_at"].isoformat(),
            "updated_at": r["updated_at"].isoformat(),
        }
        for r in rows
    ]


@router.get("/conversations/{conversation_id}")
async def get_conversation(
    conversation_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    pool = request.app.state.pool
    conv = await pool.fetchrow(
        "SELECT id, title FROM conversations WHERE id = $1 AND user_id = $2", conversation_id, user["id"]
    )
    if conv is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")
    rows = await pool.fetch(
        "SELECT id, role, content, citations, created_at FROM messages "
        "WHERE conversation_id = $1 ORDER BY id",
        conversation_id,
    )
    return {
        "id": str(conv["id"]),
        "title": conv["title"],
        "messages": [
            {
                "id": r["id"],
                "role": r["role"],
                "content": r["content"],
                "citations": json.loads(r["citations"]) if isinstance(r["citations"], str) else (r["citations"] or []),
                "created_at": r["created_at"].isoformat(),
            }
            for r in rows
        ],
    }


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: uuid.UUID, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    await request.app.state.pool.execute(
        "DELETE FROM conversations WHERE id = $1 AND user_id = $2", conversation_id, user["id"]
    )
    return {"ok": True}


@router.get("/stats")
async def stats(request: Request, user: dict = Depends(get_current_user)) -> dict:
    from ..acl import visibility_sql
    from ..config import settings
    from ..db import score_fn, search_backend

    pool = request.app.state.pool
    is_admin = user.get("role") == "admin"
    acl_args = [is_admin, user["id"], user.get("department") or "default"]
    # stats 同样按 ACL 统计，避免普通用户看到全库规模
    row = await pool.fetchrow(
        f"SELECT count(*) AS docs, coalesce(sum(chunk_count), 0)::bigint AS chunks, "
        "coalesce(sum(char_count), 0)::bigint AS chars, coalesce(sum(size_bytes), 0)::bigint AS bytes, "
        "count(*) FILTER (WHERE status = 'ready') AS ready, "
        "count(*) FILTER (WHERE status = 'failed') AS failed, "
        "count(*) FILTER (WHERE status NOT IN ('ready', 'failed')) AS pending "
        f"FROM documents d WHERE {visibility_sql()}",
        *acl_args,
    )
    users = await pool.fetchval("SELECT count(*) FROM users")
    return {
        "documents": row["docs"],
        "documents_ready": row["ready"],
        "documents_failed": row["failed"],
        "documents_pending": row["pending"],
        "chunks": row["chunks"],
        "chars": row["chars"],
        "bytes": row["bytes"],
        "users": users,
        "search_backend": search_backend(),
        "score_fn": score_fn() or "ts_rank_cd",
        "embedding_provider": settings.embedding_provider,
        "embedding_model": settings.embedding_model
        if settings.embedding_provider == "openai"
        else settings.local_embedding_model,
        "embedding_dim": settings.embedding_dim,
        "llm_model": settings.llm_model,
        "rerank_enabled": settings.rerank_enabled,
    }
