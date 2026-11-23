"""Step 05（登录限流 + 密码强度）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step05.py"
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import asyncpg
import httpx

from app.config import settings
from app.passwords import password_problem

BASE = "http://localhost:8000"
ADMIN_PWD = "admin12345"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def part_a_policy() -> None:
    print("=== Part A: 密码策略单元 ===")
    check("太短被拒", password_problem("Ab1", 8) is not None)
    check("纯字母被拒", password_problem("abcdefgh", 8) is not None)
    check("纯数字被拒", password_problem("12345678", 8) is not None)
    check("常见弱口令被拒", password_problem("admin12345", 8) is not None)
    check("含邮箱用户名被拒", password_problem("alice2024", 8, "alice@test.local") is not None)
    check("合规密码通过", password_problem("Str0ngPass", 8, "alice@test.local") is None)


async def main() -> int:
    part_a_policy()
    tag = f"step05verify_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    good = "Str0ngPass1"

    async with httpx.AsyncClient(base_url=BASE, timeout=20.0) as c:
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        if r.status_code != 200:
            print(f"[SKIP] admin 登录失败 status={r.status_code}")
            return 1
        ah = {"Authorization": f"Bearer {r.json()['access_token']}"}

        print("=== Part B: 管理员建用户时的密码策略 ===")
        # 纯数字 → 400
        r = await c.post(
            "/api/auth/users",
            json={"email": f"{tag}_b1@test.local", "password": "12345678", "display_name": "x"},
            headers=ah,
        )
        check("建用户拒绝纯数字密码(400)", r.status_code == 400, f"status={r.status_code} body={r.text[:80]}")
        # 太短 → 422（pydantic min_length）
        r = await c.post(
            "/api/auth/users",
            json={"email": f"{tag}_b2@test.local", "password": "ab1", "display_name": "x"},
            headers=ah,
        )
        check("建用户拒绝过短密码(422)", r.status_code == 422, f"status={r.status_code}")

        print("=== Part C: 登录限流 ===")
        email = f"{tag}@test.local"
        r = await c.post(
            "/api/auth/users",
            json={"email": email, "password": good, "display_name": "限流测试"},
            headers=ah,
        )
        check("建用户成功(合规密码)", r.status_code == 201, f"status={r.status_code}")

        # 连续错误密码，达到阈值后应 429
        codes = []
        for _ in range(settings.login_max_attempts + 1):
            rr = await c.post("/api/auth/login", json={"email": email, "password": "Wr0ngPass"})
            codes.append(rr.status_code)
        check(
            f"前 {settings.login_max_attempts} 次失败返 401",
            codes[: settings.login_max_attempts] == [401] * settings.login_max_attempts,
            f"codes={codes}",
        )
        check("超出阈值返 429", codes[-1] == 429, f"codes={codes}")

        # 即使密码正确也被拦（防爆破优先）
        rr = await c.post("/api/auth/login", json={"email": email, "password": good})
        check("封禁期内正确密码也被拦(429)", rr.status_code == 429, f"status={rr.status_code}")
        check("429 带 Retry-After 头", "retry-after" in {k.lower() for k in rr.headers.keys()},
              f"headers={dict(rr.headers)}")
        print(f"  429 body: {rr.text[:80]}")

        print("=== Part D: 另一账号不受影响 / 成功登录清空计数 ===")
        email2 = f"{tag}_ok@test.local"
        await c.post("/api/auth/users", json={"email": email2, "password": good, "display_name": "正常"}, headers=ah)
        for _ in range(2):
            await c.post("/api/auth/login", json={"email": email2, "password": "Wr0ngPass"})
        r = await c.post("/api/auth/login", json={"email": email2, "password": good})
        check("未达阈值时可正常登录(200)", r.status_code == 200, f"status={r.status_code}")
        # 成功后计数已清空：再错 1 次应是 401 而不是 429
        r = await c.post("/api/auth/login", json={"email": email2, "password": "Wr0ngPass"})
        check("成功登录后计数被重置(401 而非 429)", r.status_code == 401, f"status={r.status_code}")
        # 独立账号不受前一个被封账号影响
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        check("其他账号不受封禁影响(200)", r.status_code == 200, f"status={r.status_code}")

    conn = await asyncpg.connect(dsn=settings.database_url)
    await conn.execute("DELETE FROM users WHERE email LIKE 'step05verify_%'")
    await conn.close()

    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
