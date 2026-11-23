"""问答（SSE 流式）与历史会话。"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import AsyncIterator

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from ..audit import record as audit_record
from ..config import settings
from ..errors import public_message, request_id_of
from ..metrics import LLM_TOKENS
from ..rag.citecheck import check_refs
from ..rag.generate import build_messages, no_context_answer, stream_answer
from ..rag.search import build_citations, hybrid_search
from ..security import get_current_user

router = APIRouter(prefix="/api", tags=["chat"])
log = logging.getLogger(__name__)


class ChatIn(BaseModel):
    question: str = Field(min_length=1, max_length=4000)
    conversation_id: uuid.UUID | None = None
    top_k: int | None = Field(default=None, ge=1, le=20)


def _sse(event: str, data) -> str:
    payload = json.dumps(data, ensure_ascii=False)
    return f"event: {event}\ndata: {payload}\n\n"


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
            rows = await hybrid_search(question, payload.top_k, user=user)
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
                messages = build_messages(question, rows, history)
                async for piece in stream_answer(messages, on_usage=_on_usage):
                    answer_parts.append(piece)
                    yield _sse("token", {"t": piece})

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
    return StreamingResponse(event_stream(), media_type="text/event-stream", headers=headers)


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
