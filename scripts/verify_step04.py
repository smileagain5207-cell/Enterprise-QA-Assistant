"""Step 04（禁用 query token + token 撤销/登出失效）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step04.py"
输出只打 PASS/FAIL 与结论，不打堆栈。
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
    tag = f"step04verify_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    email = f"{tag}@test.local"
    pwd0, pwd1, pwd2 = "Passw0rd-1", "Passw0rd-2", "Passw0rd-3"

    async with httpx.AsyncClient(base_url=BASE, timeout=20.0) as c:
        # admin 建用户
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        if r.status_code != 200:
            print(f"[SKIP] admin 登录失败 status={r.status_code}")
            return 1
        ah = {"Authorization": f"Bearer {r.json()['access_token']}"}
        r = await c.post(
            "/api/auth/users",
            json={"email": email, "password": pwd0, "display_name": "step04", "department": "default"},
            headers=ah,
        )
        check("admin 建用户", r.status_code == 201, f"status={r.status_code}")

        # 用户登录拿 t1
        r = await c.post("/api/auth/login", json={"email": email, "password": pwd0})
        check("登录成功", r.status_code == 200, f"status={r.status_code}")
        t1 = r.json()["access_token"]

        # --- A. query string token 必须失效 ---
        r = await c.get(f"/api/auth/me?token={t1}")
        check("?token= 传参被拒(401)", r.status_code == 401, f"status={r.status_code} body={r.text[:80]}")
        # header 正常
        r = await c.get("/api/auth/me", headers={"Authorization": f"Bearer {t1}"})
        check("header 传参正常(200)", r.status_code == 200, f"status={r.status_code}")

        # --- B. 改密后旧 token 失效 + 返回新 token 可用 ---
        r = await c.post(
            "/api/auth/change-password",
            json={"old_password": pwd0, "new_password": pwd1},
            headers={"Authorization": f"Bearer {t1}"},
        )
        check("改密成功", r.status_code == 200, f"status={r.status_code}")
        t2 = r.json().get("access_token") if r.status_code == 200 else None
        check("改密返回新 token", bool(t2))

        r = await c.get("/api/auth/me", headers={"Authorization": f"Bearer {t1}"})
        check("改密后旧 token 失效(401)", r.status_code == 401, f"status={r.status_code} body={r.text[:80]}")
        r = await c.get("/api/auth/me", headers={"Authorization": f"Bearer {t2}"})
        check("新 token 可用(200)", r.status_code == 200, f"status={r.status_code}")

        # --- C. 登出后该 token 失效 ---
        r = await c.post("/api/auth/logout", headers={"Authorization": f"Bearer {t2}"})
        check("登出成功", r.status_code == 200, f"status={r.status_code}")
        r = await c.get("/api/auth/me", headers={"Authorization": f"Bearer {t2}"})
        check("登出后 token 失效(401)", r.status_code == 401, f"status={r.status_code} body={r.text[:80]}")

        # 重新登录仍可（账号未被锁）
        r = await c.post("/api/auth/login", json={"email": email, "password": pwd1})
        check("登出后可重新登录", r.status_code == 200, f"status={r.status_code}")

    # --- D. token 里带 ver 声明 ---
    import jwt

    payload = jwt.decode(t1, settings.secret_key, algorithms=["HS256"])
    check("JWT 含 ver 声明", "ver" in payload, f"keys={sorted(payload.keys())}")

    conn = await asyncpg.connect(dsn=settings.database_url)
    v = await conn.fetchval("SELECT token_version FROM users WHERE email = $1", email)
    check("token_version 已递增(>=2)", (v or 0) >= 2, f"token_version={v}")
    await conn.execute("DELETE FROM users WHERE email LIKE 'step04verify_%'")
    await conn.close()

    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
