"""Step 13（引用编号校验 + 点踩反馈）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step13.py"
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import asyncpg
import httpx

from app.config import settings
from app.rag.citecheck import check_refs

BASE = "http://localhost:8000"
ADMIN_PWD = "admin12345"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


async def main() -> int:
    print("=== Part A: 引用校验单元 ===")
    check("超范围引用被识别", check_refs("看 [9]", 3)["invalid"] == [9])
    check("合法引用通过", check_refs("看 [1][3]", 3)["ok"] is True)
    check("无引用时 ok=True", check_refs("没有引用", 0)["ok"] is True)

    tag = f"step13verify_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    email = f"{tag}@test.local"
    pwd = "Str0ngPass1"

    async with httpx.AsyncClient(base_url=BASE, timeout=90.0) as c:
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        if r.status_code != 200:
            print(f"[SKIP] admin 登录失败 status={r.status_code}")
            return 1
        ah = {"Authorization": f"Bearer {r.json()['access_token']}"}

        await c.post("/api/auth/users", json={"email": email, "password": pwd, "display_name": "反馈测试"}, headers=ah)
        r = await c.post("/api/auth/login", json={"email": email, "password": pwd})
        uh = {"Authorization": f"Bearer {r.json()['access_token']}"}

        print("=== Part B: 问答流里的引用校验事件 ===")
        r = await c.post("/api/chat", json={"question": "系统能做什么？请给一句话"}, headers=uh)
        check("问答 200", r.status_code == 200, f"status={r.status_code}")
        body = r.text
        check("SSE 含 citations 事件", "event: citations" in body)
        check("SSE 含 done 事件", "event: done" in body)
        # warnings 只在模型写出越界引用时出现，属于条件断言
        has_warn = "event: warnings" in body
        print(f"  [INFO] 本次是否触发 warnings 事件：{has_warn}（取决于模型是否写出越界引用）")

        print("=== Part C: 反馈写入与统计 ===")
        r = await c.get("/api/conversations", headers=uh)
        conv = r.json()[0]
        conv_id = conv["id"]
        r = await c.get(f"/api/conversations/{conv_id}", headers=uh)
        msgs = [m for m in r.json()["messages"] if m["role"] == "assistant"]
        msg_id = msgs[-1]["id"] if msgs else None
        check("拿到 assistant 消息 id", msg_id is not None, f"message_id={msg_id}")

        r = await c.post(
            "/api/feedback",
            json={"message_id": msg_id, "rating": -1, "comment": "回答没覆盖到重点", "citation_ok": True},
            headers=uh,
        )
        check("点踩成功(201)", r.status_code == 201, f"status={r.status_code} body={r.text[:120]}")

        r = await c.post("/api/feedback", json={"rating": 1, "conversation_id": conv_id}, headers=uh)
        check("点赞(按会话)成功(201)", r.status_code == 201, f"status={r.status_code}")

        r = await c.post("/api/feedback", json={"rating": 5}, headers=uh)
        check("非法 rating 被拒(400)", r.status_code == 400, f"status={r.status_code}")

        r = await c.get("/api/feedback/stats", headers=ah)
        check("管理员可见统计(200)", r.status_code == 200, f"status={r.status_code}")
        s = r.json()["summary"] if r.status_code == 200 else {}
        check("统计含 up/down", s.get("up", 0) >= 1 and s.get("down", 0) >= 1, f"summary={s}")

        r = await c.get("/api/feedback/stats", headers=uh)
        check("普通用户看统计被拒(403)", r.status_code == 403, f"status={r.status_code}")

        print("=== Part D: 越权反馈防护 ===")
        other = f"{tag}_other@test.local"
        await c.post("/api/auth/users", json={"email": other, "password": pwd, "display_name": "别人"}, headers=ah)
        r = await c.post("/api/auth/login", json={"email": other, "password": pwd})
        oh = {"Authorization": f"Bearer {r.json()['access_token']}"}
        r = await c.post("/api/feedback", json={"message_id": msg_id, "rating": 1}, headers=oh)
        check("不能给别人的消息反馈(404)", r.status_code == 404, f"status={r.status_code}")

        print("=== Part E: 检索日志 ===")
        r = await c.get("/api/audit/logs?action=chat&limit=3", headers=ah)
        check("审计里有 chat 记录", r.status_code == 200 and len(r.json()["items"]) > 0)

    conn = await asyncpg.connect(dsn=settings.database_url)
    n_logs = await conn.fetchval("SELECT count(*) FROM search_logs")
    check("search_logs 有数据", (n_logs or 0) > 0, f"rows={n_logs}")
    n_fb = await conn.fetchval("SELECT count(*) FROM answer_feedback")
    check("answer_feedback 有数据", (n_fb or 0) >= 2, f"rows={n_fb}")
    await conn.execute("DELETE FROM users WHERE email LIKE 'step13verify_%'")
    await conn.close()

    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
