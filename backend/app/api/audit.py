"""审计日志查询（管理员）。"""

from __future__ import annotations

import json

from fastapi import APIRouter, Depends, Query, Request

from ..security import require_admin

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("/logs")
async def list_logs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=500),
    action: str = "",
    actor_email: str = "",
    admin: dict = Depends(require_admin),
) -> dict:
    sql = (
        "SELECT id, created_at, actor_id, actor_email, action, target_type, target_id, "
        "detail, ip, request_id, ok FROM audit_logs WHERE 1 = 1"
    )
    args: list = []
    if action.strip():
        args.append(action.strip())
        sql += f" AND action = ${len(args)}"
    if actor_email.strip():
        args.append(f"%{actor_email.strip()}%")
        sql += f" AND actor_email ILIKE ${len(args)}"
    args.append(limit)
    sql += f" ORDER BY id DESC LIMIT ${len(args)}"

    rows = await request.app.state.pool.fetch(sql, *args)
    return {
        "items": [
            {
                "id": r["id"],
                "created_at": r["created_at"].isoformat(),
                "actor_id": str(r["actor_id"]) if r["actor_id"] else None,
                "actor_email": r["actor_email"],
                "action": r["action"],
                "target_type": r["target_type"],
                "target_id": r["target_id"],
                "detail": json.loads(r["detail"]) if isinstance(r["detail"], str) else (r["detail"] or {}),
                "ip": r["ip"],
                "request_id": r["request_id"],
                "ok": r["ok"],
            }
            for r in rows
        ]
    }
