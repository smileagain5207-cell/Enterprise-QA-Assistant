"""Step 06（CORS 白名单配置化）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step06.py"

分两层：
  A. 单元：Settings.cors_origin_list 解析规则（dev 留空=*，prod 留空=拒绝，逗号分隔+去尾斜杠）
  B. HTTP：真实服务的 preflight 响应随环境变化
"""

from __future__ import annotations

import asyncio
import sys

import httpx

from app.config import Settings

BASE = "http://localhost:8000"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def part_a() -> None:
    print("=== Part A: cors_origin_list 解析 ===")
    dev_empty = Settings(app_env="dev", cors_origins="")
    check("dev 留空 → ['*']", dev_empty.cors_origin_list == ["*"], str(dev_empty.cors_origin_list))

    prod_empty = Settings(app_env="prod", cors_origins="")
    check("prod 留空 → []（拒绝跨域）", prod_empty.cors_origin_list == [], str(prod_empty.cors_origin_list))

    multi = Settings(app_env="prod", cors_origins="https://kb.example.com, https://admin.example.com/")
    check(
        "多域名逗号分隔 + 去尾斜杠",
        multi.cors_origin_list == ["https://kb.example.com", "https://admin.example.com"],
        str(multi.cors_origin_list),
    )

    spaces = Settings(app_env="prod", cors_origins="  ,  https://a.com  ,, ")
    check("空项被忽略", spaces.cors_origin_list == ["https://a.com"], str(spaces.cors_origin_list))


async def part_b() -> None:
    print("=== Part B: 真实服务 preflight ===")
    async with httpx.AsyncClient(base_url=BASE, timeout=15.0) as c:
        # 允许的来源
        r = await c.options(
            "/api/documents",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        allow = r.headers.get("access-control-allow-origin")
        check("白名单来源允许跨域", allow == "http://localhost:3000", f"acao={allow} status={r.status_code}")

        # 非白名单来源
        r = await c.options(
            "/api/documents",
            headers={
                "Origin": "http://evil.example.com",
                "Access-Control-Request-Method": "GET",
            },
        )
        allow2 = r.headers.get("access-control-allow-origin")
        check("非白名单来源被拒", allow2 != "http://evil.example.com" and allow2 != "*", f"acao={allow2} status={r.status_code}")

        # X-Request-ID 需在 expose_headers 里（前端才能读到）
        r = await c.get("/health", headers={"Origin": "http://localhost:3000"})
        check("X-Request-ID 可被前端读取", "x-request-id" in r.headers.get("access-control-expose-headers", "").lower(),
              f"expose={r.headers.get('access-control-expose-headers')}")


async def main() -> int:
    part_a()
    await part_b()
    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
