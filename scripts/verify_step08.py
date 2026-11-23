"""Step 08（审计日志）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step08.py"
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import asyncpg
import httpx

from app.config import settings

BASE = "http://localhost:8000"
ADMIN_PWD = "admin12345"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


async def main() -> int:
    tag = f"step08verify_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    email = f"{tag}@test.local"
    pwd = "Str0ngPass1"
    tmp = None

    async with httpx.AsyncClient(base_url=BASE, timeout=20.0) as c:
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        if r.status_code != 200:
            print(f"[SKIP] admin 登录失败 status={r.status_code}")
            return 1
        ah = {"Authorization": f"Bearer {r.json()['access_token']}"}

        # 1) 登录成功 → login 记录
        r = await c.get("/api/audit/logs?action=login&limit=5", headers=ah)
        check("admin 可读审计日志", r.status_code == 200, f"status={r.status_code}")
        items = r.json()["items"] if r.status_code == 200 else []
        acts = [i["action"] for i in items]
        check("存在 login 记录", "login" in acts, f"actions={acts}")
        first = items[0] if items else {}
        check("审计含 ip / request_id / 时间", bool(first.get("ip")) and bool(first.get("request_id")) and bool(first.get("created_at")),
              f"ip={first.get('ip')} rid={first.get('request_id')}")

        # 2) 登录失败 → login_failed，且 ok=false
        r = await c.post("/api/auth/login", json={"email": email, "password": "Wr0ngPass1"})
        check("错误密码登录失败(401)", r.status_code == 401, f"status={r.status_code}")
        r = await c.get("/api/audit/logs?action=login_failed&limit=5", headers=ah)
        items = r.json()["items"]
        hit = [i for i in items if i["actor_email"] == email]
        check("记录 login_failed 且 ok=false", bool(hit) and hit[0]["ok"] is False, f"hit={hit[:1]}")

        # 3) 建用户 → user_create
        r = await c.post(
            "/api/auth/users",
            json={"email": email, "password": pwd, "display_name": "审计验证", "department": "qa"},
            headers=ah,
        )
        check("建用户成功(201)", r.status_code == 201, f"status={r.status_code}")
        r = await c.get("/api/audit/logs?action=user_create&limit=10", headers=ah)
        items = r.json()["items"]
        hit = [i for i in items if i["target_id"] and i["detail"].get("email") == email]
        check("记录 user_create 含 department", bool(hit) and hit[0]["detail"].get("department") == "qa", f"hit={hit[:1]}")

        # 4) 用户登录 + 上传 + 删除 → upload / delete
        r = await c.post("/api/auth/login", json={"email": email, "password": pwd})
        tok = r.json()["access_token"]
        uh = {"Authorization": f"Bearer {tok}"}
        tmp = f"/tmp/{tag}.txt"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write("审计验证文档内容，用于测试 upload/delete 审计记录。" * 5)
        with open(tmp, "rb") as f:
            r = await c.post("/api/documents", files={"files": (os.path.basename(tmp), f, "text/plain")},
                             data={"classification": "1"}, headers=uh)
        check("上传成功", r.status_code == 201, f"status={r.status_code}")
        doc_id = r.json()["results"][0].get("doc_id") if r.status_code == 201 else None
        check("拿到 doc_id", bool(doc_id))

        r = await c.get(f"/api/audit/logs?action=upload&limit=5", headers=ah)
        items = r.json()["items"]
        hit = [i for i in items if i["target_id"] == str(doc_id)]
        check("记录 upload 含文件名", bool(hit) and "filename" in hit[0]["detail"], f"hit={hit[:1]}")

        r = await c.delete(f"/api/documents/{doc_id}", headers=uh)
        check("删除成功", r.status_code == 200, f"status={r.status_code}")
        r = await c.get("/api/audit/logs?action=delete&limit=5", headers=ah)
        items = r.json()["items"]
        hit = [i for i in items if i["target_id"] == str(doc_id)]
        check("记录 delete 含文件名", bool(hit) and "filename" in hit[0]["detail"], f"hit={hit[:1]}")

        # 5) 问答 → chat（记录长度，不记全文）
        r = await c.post("/api/chat", json={"question": "审计验证：任意问题"}, headers=uh)
        check("问答接口可调用", r.status_code == 200, f"status={r.status_code}")
        await r.aclose()
        r = await c.get("/api/audit/logs?action=chat&limit=5", headers=ah)
        items = r.json()["items"]
        check("记录 chat 且不含问题全文",
              bool(items) and "question_chars" in items[0]["detail"] and "question" not in items[0]["detail"],
              f"detail={items[0]['detail'] if items else None}")

        # 6) 权限：普通用户不能读审计
        r = await c.get("/api/audit/logs", headers=uh)
        check("普通用户读审计被拒(403)", r.status_code == 403, f"status={r.status_code}")

    if tmp and os.path.exists(tmp):
        os.remove(tmp)

    conn = await asyncpg.connect(dsn=settings.database_url)
    total = await conn.fetchval("SELECT count(*) FROM audit_logs")
    check("audit_logs 表有数据", (total or 0) > 0, f"rows={total}")
    await conn.execute("DELETE FROM users WHERE email LIKE 'step08verify_%'")
    await conn.close()

    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
