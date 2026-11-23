"""回答反馈（点赞/点踩）。

闭环意义：RAG 的效果调优（top_k / rrf_k / 提示词）需要真实反馈数据；
没有反馈，改进只能靠“感觉”。数据也是评测集的原始素材。
"""

from __future__ import annotations

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field

from ..audit import record as audit_record
from ..security import get_current_user, require_admin

router = APIRouter(prefix="/api/feedback", tags=["feedback"])


class FeedbackIn(BaseModel):
    message_id: int | None = None
    conversation_id: uuid.UUID | None = None
    rating: int = Field(description="1 = 有用, -1 = 没用")
    comment: str = Field(default="", max_length=1000)
    citation_ok: bool | None = None


@router.post("", status_code=status.HTTP_201_CREATED)
async def create_feedback(
    payload: FeedbackIn, request: Request, user: dict = Depends(get_current_user)
) -> dict:
    if payload.rating not in (1, -1):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "rating 只能是 1 或 -1")
    pool = request.app.state.pool

    # 归属校验：只能对自己会话里的消息反馈，避免猜 id 乱刷
    conversation_id = payload.conversation_id
    if payload.message_id is not None:
        row = await pool.fetchrow(
            "SELECT m.conversation_id FROM messages m "
            "JOIN conversations c ON c.id = m.conversation_id "
            "WHERE m.id = $1 AND c.user_id = $2",
            payload.message_id,
            user["id"],
        )
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "消息不存在")
        conversation_id = row["conversation_id"]
    elif conversation_id is not None:
        owned = await pool.fetchval(
            "SELECT 1 FROM conversations WHERE id = $1 AND user_id = $2", conversation_id, user["id"]
        )
        if not owned:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "会话不存在")

    fid = await pool.fetchval(
        "INSERT INTO answer_feedback (message_id, conversation_id, user_id, rating, comment, citation_ok) "
        "VALUES ($1, $2, $3, $4, $5, $6) RETURNING id",
        payload.message_id,
        conversation_id,
        user["id"],
        payload.rating,
        payload.comment.strip(),
        payload.citation_ok,
    )
    await audit_record(
        pool, action="feedback", request=request, actor=user,
        target_type="message", target_id=payload.message_id or "",
        detail={"rating": payload.rating, "has_comment": bool(payload.comment.strip())},
    )
    return {"ok": True, "id": fid}


@router.get("/stats")
async def stats(
    request: Request,
    days: int = Query(default=30, ge=1, le=365),
    admin: dict = Depends(require_admin),
) -> dict:
    pool = request.app.state.pool
    row = await pool.fetchrow(
        """
        SELECT count(*)::int AS total,
               count(*) FILTER (WHERE rating = 1)::int AS up,
               count(*) FILTER (WHERE rating = -1)::int AS down
        FROM answer_feedback
        WHERE created_at >= now() - ($1::int || ' days')::interval
        """,
        days,
    )
    daily = await pool.fetch(
        """
        SELECT to_char(date_trunc('day', created_at), 'YYYY-MM-DD') AS day,
               count(*) FILTER (WHERE rating = 1)::int AS up,
               count(*) FILTER (WHERE rating = -1)::int AS down
        FROM answer_feedback
        WHERE created_at >= now() - ($1::int || ' days')::interval
        GROUP BY 1 ORDER BY 1 DESC
        """,
        days,
    )
    recent_down = await pool.fetch(
        """
        SELECT f.id, f.created_at, f.comment, u.email
        FROM answer_feedback f LEFT JOIN users u ON u.id = f.user_id
        WHERE f.rating = -1
        ORDER BY f.id DESC LIMIT 20
        """
    )
    total = row["total"] or 0
    return {
        "summary": {
            "total": total,
            "up": row["up"],
            "down": row["down"],
            "satisfaction": round(row["up"] / total, 4) if total else None,
        },
        "daily": [{"day": r["day"], "up": r["up"], "down": r["down"]} for r in daily],
        "recent_down": [
            {
                "id": r["id"],
                "created_at": r["created_at"].isoformat(),
                "comment": r["comment"],
                "email": r["email"] or "",
            }
            for r in recent_down
        ],
    }
