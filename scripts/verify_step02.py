"""Step 02（密钥/默认管理员密码/注册开关）验证脚本。

在 api 容器内运行（api 已启动时）：
    docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step02.py"

分两部分：
  A. 启动安全校验逻辑（monkeypatch settings，验证 prod 拒绝 / dev 仅告警）
  B. HTTP 端到端（admin 建用户 → 改密 → 旧密码 401 / 新密码 200 → 自助注册被拒）
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import asyncpg
import httpx

from app.config import settings
from app.main import _check_security_config

BASE = "http://localhost:8000"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def part_a() -> None:
    print("=== Part A: 启动安全校验 ===")
    orig = (settings.secret_key, settings.app_env, settings.admin_password)
    try:
        settings.secret_key = "change-me-please-use-a-long-random-string"
        settings.admin_password = "admin12345"

        settings.app_env = "dev"
        try:
            _check_security_config()
            check("dev 默认密钥仅告警不抛错", True)
        except RuntimeError as exc:
            check("dev 默认密钥仅告警不抛错", False, str(exc))

        settings.app_env = "prod"
        try:
            _check_security_config()
            check("prod 默认密钥拒绝启动", False)
        except RuntimeError:
            check("prod 默认密钥拒绝启动", True)

        # prod 但密钥合规 → 应通过（不抛错）
        settings.secret_key = "x" * 48
        settings.admin_password = "a-strong-random-password"
        try:
            _check_security_config()
            check("prod 合规密钥通过", True)
        except RuntimeError as exc:
            check("prod 合规密钥通过", False, str(exc))
    finally:
        settings.secret_key, settings.app_env, settings.admin_password = orig


async def part_b() -> None:
    print("=== Part B: HTTP 端到端 ===")
    tag = f"step02verify_{os.getpid()}_{uuid.uuid4().hex[:6]}"
    email = f"{tag}@test.local"
    # 注意：seed 出来的 admin 密码仍是历史默认值 admin12345（改 .env 不影响已存在的账号）。
    admin_pwd = "admin12345"

    async with httpx.AsyncClient(base_url=BASE, timeout=20.0) as client:
        # 1) admin 登录
        r = await client.post("/api/auth/login", json={"email": "admin@example.com", "password": admin_pwd})
        ok = r.status_code == 200
        check("admin 登录", ok, f"status={r.status_code}")
        if not ok:
            print("  resp:", r.text[:200])
            return
        admin_token = r.json()["access_token"]
        ah = {"Authorization": f"Bearer {admin_token}"}

        # 2) admin 创建用户（关闭自助注册后的正式入口）
        r = await client.post(
            "/api/auth/users",
            json={"email": email, "password": "temp12345", "display_name": "验证用户", "department": "default"},
            headers=ah,
        )
        check("admin 创建用户", r.status_code == 201, f"status={r.status_code} body={r.text[:120]}")

        # 3) 新用户登录
        r = await client.post("/api/auth/login", json={"email": email, "password": "temp12345"})
        check("新用户登录", r.status_code == 200, f"status={r.status_code}")
        user_token = r.json()["access_token"]
        uh = {"Authorization": f"Bearer {user_token}"}

        # 4) 改密
        r = await client.post(
            "/api/auth/change-password",
            json={"old_password": "temp12345", "new_password": "new67890"},
            headers=uh,
        )
        check("改密成功", r.status_code == 200 and r.json().get("ok") is True, f"status={r.status_code} body={r.text[:120]}")

        # 5) 旧密码登录 → 401
        r = await client.post("/api/auth/login", json={"email": email, "password": "temp12345"})
        check("旧密码登录被拒(401)", r.status_code == 401, f"status={r.status_code}")

        # 6) 新密码登录 → 200
        r = await client.post("/api/auth/login", json={"email": email, "password": "new67890"})
        check("新密码登录成功(200)", r.status_code == 200, f"status={r.status_code}")

        # 7) 自助注册被拒（allow_register 默认 False）
        r = await client.post(
            "/api/auth/register",
            json={"email": f"{tag}_reg@test.local", "password": "whatever123", "display_name": "x"},
        )
        check("自助注册被拒(403)", r.status_code == 403, f"status={r.status_code} body={r.text[:120]}")

    # 清理测试用户
    conn = await asyncpg.connect(dsn=settings.database_url)
    await conn.execute("DELETE FROM users WHERE email LIKE $1", "step02verify_%")
    await conn.close()


async def main() -> int:
    part_a()
    await part_b()
    print("-" * 60)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
