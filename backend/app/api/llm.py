"""LLM 用量与成本查询（管理员）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request

from ..security import require_admin

router = APIRouter(prefix="/api/llm", tags=["llm"])


@router.get("/usage")
async def usage(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    days: int = Query(default=30, ge=1, le=365),
    admin: dict = Depends(require_admin),
) -> dict:
    """按天汇总 + 最近明细。仅管理员可见（成本数据属于经营信息）。"""
    pool = request.app.state.pool

    summary = await pool.fetchrow(
        """
        SELECT count(*) AS calls,
               coalesce(sum(prompt_tokens), 0)::bigint AS prompt_tokens,
               coalesce(sum(completion_tokens), 0)::bigint AS completion_tokens,
               coalesce(sum(total_tokens), 0)::bigint AS total_tokens,
               coalesce(sum(cost), 0)::numeric AS cost
        FROM llm_usage
        WHERE created_at >= now() - ($1::int || ' days')::interval
        """,
        days,
    )
    daily = await pool.fetch(
        """
        SELECT to_char(date_trunc('day', created_at), 'YYYY-MM-DD') AS day,
               count(*)::int AS calls,
               coalesce(sum(total_tokens), 0)::bigint AS tokens,
               coalesce(sum(cost), 0)::numeric AS cost
        FROM llm_usage
        WHERE created_at >= now() - ($1::int || ' days')::interval
        GROUP BY 1 ORDER BY 1 DESC
        """,
        days,
    )
    by_user = await pool.fetch(
        """
        SELECT coalesce(u.email, '(已删除用户)') AS email,
               count(*)::int AS calls,
               coalesce(sum(l.total_tokens), 0)::bigint AS tokens,
               coalesce(sum(l.cost), 0)::numeric AS cost
        FROM llm_usage l LEFT JOIN users u ON u.id = l.user_id
        WHERE l.created_at >= now() - ($1::int || ' days')::interval
        GROUP BY 1 ORDER BY tokens DESC LIMIT 20
        """,
        days,
    )
    recent = await pool.fetch(
        """
        SELECT id, created_at, model, prompt_tokens, completion_tokens, total_tokens, cost, currency, request_id
        FROM llm_usage ORDER BY id DESC LIMIT $1
        """,
        limit,
    )
    return {
        "summary": {
            "calls": summary["calls"],
            "prompt_tokens": summary["prompt_tokens"],
            "completion_tokens": summary["completion_tokens"],
            "total_tokens": summary["total_tokens"],
            "cost": float(summary["cost"]),
        },
        "daily": [
            {"day": r["day"], "calls": r["calls"], "tokens": r["tokens"], "cost": float(r["cost"])}
            for r in daily
        ],
        "by_user": [
            {"email": r["email"], "calls": r["calls"], "tokens": r["tokens"], "cost": float(r["cost"])}
            for r in by_user
        ],
        "recent": [
            {
                "id": r["id"],
                "created_at": r["created_at"].isoformat(),
                "model": r["model"],
                "prompt_tokens": r["prompt_tokens"],
                "completion_tokens": r["completion_tokens"],
                "total_tokens": r["total_tokens"],
                "cost": float(r["cost"]),
                "currency": r["currency"],
                "request_id": r["request_id"],
            }
            for r in recent
        ],
    }
