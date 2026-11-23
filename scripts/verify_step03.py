"""Step 03（500 不回显异常原文 + request_id）验证脚本。

在 api 容器内运行：
    docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step03.py"

策略：
  A. 进程内 TestClient：临时挂一个「必定抛异常且异常文本里带敏感串」的路由，
     断言响应体里不含这些敏感串，且带 request_id / X-Request-ID。
  B. 进程内：不跑 lifespan 直接打真实路由（app.state.pool 缺失 → 未捕获异常），
     断言同样是通用文案。
  C. 进程内 httpx → 真实服务：业务错误（400/401/404）必须保持人话，不能被吞成通用 500。
  D. 单元：DocumentOut.error 对非上传者/非管理员必须为 None。
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

from fastapi.testclient import TestClient

from app.main import app
from app.api.documents import DocumentOut

BASE = "http://localhost:8000"
FAILED: list[str] = []

# 这些是绝不能出现在响应体里的东西
SENSITIVE = [
    "Traceback",
    "asyncpg",
    "SELECT",
    "10.0.0.1",
    "postgresql://",
    "/data/uploads",
    "sk-",
    "RuntimeError",
    "<html>",
]


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def leaks(text: str) -> list[str]:
    low = text
    return [s for s in SENSITIVE if s.lower() in low.lower()]


def part_a_and_b() -> None:
    print("=== Part A: 异常处理器不外泄信息 ===")

    @app.get("/__verify_boom")
    async def _boom():  # noqa: ANN202
        raise RuntimeError(
            "SELECT * FROM users WHERE token='sk-leaked'; host=10.0.0.1; "
            "dsn=postgresql://rag:rag@db:5432/rag; path=/data/uploads/secret.pdf"
        )

    # 注意：不用 with，避免触发 lifespan（不需要真连库）
    client = TestClient(app, raise_server_exceptions=False)
    r = client.get("/__verify_boom")
    body = r.text
    check("状态码 500", r.status_code == 500, f"status={r.status_code}")
    check("响应体无敏感串", not leaks(body), f"leaked={leaks(body)}")
    check("响应体含 request_id 字段", '"request_id"' in body, body[:160])
    check("响应头带 X-Request-ID", bool(r.headers.get("X-Request-ID")), f"header={r.headers.get('X-Request-ID')}")
    check("detail 是通用文案", "服务器内部错误" in body, body[:160])
    print("  响应体样例:", body[:200])

    print("=== Part B: 未初始化依赖也走通用文案 ===")
    # app.state.pool 不存在 → 真实路由内部抛 AttributeError → 应被统一处理
    r2 = client.get("/api/stats", headers={"Authorization": "Bearer fake"})
    # 401 是业务异常（鉴权），不是未捕获异常；这里只确认没有裸栈信息
    check("真实路由无敏感串", not leaks(r2.text), f"leaked={leaks(r2.text)}")
    print(f"  /api/stats status={r2.status_code} body={r2.text[:120]}")

    print("=== Part A2: 请求头带 X-Request-ID 时透传 ===")
    rid_in = "verify-rid-123456"
    r3 = client.get("/__verify_boom", headers={"X-Request-ID": rid_in})
    check("透传客户端 request_id", rid_in in r3.text or r3.headers.get("X-Request-ID") == rid_in,
          f"header={r3.headers.get('X-Request-ID')}")


async def part_c() -> None:
    print("=== Part C: 真实服务的业务错误仍是人话 ===")
    import httpx

    async with httpx.AsyncClient(base_url=BASE, timeout=20.0) as c:
        # 未登录 → 401 且文案可读
        r = await c.get("/api/documents")
        check("未登录返回 401 而非 500", r.status_code == 401, f"status={r.status_code}")
        check("401 文案可读", "登录凭证" in r.text, r.text[:120])

        # 不存在的文档 → 404
        r = await c.get(f"/api/documents/{uuid.uuid4()}")
        check("无 token 的文档详情返 401", r.status_code == 401, f"status={r.status_code}")

        # 登录后：不存在的文档 → 404
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": "admin12345"})
        if r.status_code == 200:
            tok = r.json()["access_token"]
            h = {"Authorization": f"Bearer {tok}"}
            r = await c.get(f"/api/documents/{uuid.uuid4()}", headers=h)
            check("不存在文档返 404 且文案可读", r.status_code == 404 and "文档不存在" in r.text,
                  f"status={r.status_code} body={r.text[:120]}")
            r = await c.get("/api/documents", headers=h)
            check("文档列表 200 且带 X-Request-ID", r.status_code == 200 and bool(r.headers.get("X-Request-ID")),
                  f"status={r.status_code} rid={r.headers.get('X-Request-ID')}")
        else:
            print(f"  [SKIP] admin 登录失败（status={r.status_code}），跳过鉴权后用例")


def part_d() -> None:
    print("=== Part D: DocumentOut.error 门控 ===")
    owner_id = uuid.uuid4()
    other_id = uuid.uuid4()
    row = {
        "id": uuid.uuid4(),
        "filename": "boom.txt",
        "ext": ".txt",
        "size_bytes": 1,
        "status": "failed",
        "stage": "失败",
        "progress": 0,
        "error": "处理失败（HTTPStatusError），请查看服务日志或联系管理员",
        "page_count": 0,
        "char_count": 0,
        "chunk_count": 0,
        "parser": None,
        "department": "default",
        "classification": 1,
        "uploader_email": "owner@test.local",
        "uploaded_by": owner_id,
        "created_at": __import__("datetime").datetime.now(__import__("datetime").UTC),
        "updated_at": __import__("datetime").datetime.now(__import__("datetime").UTC),
    }
    owner = {"id": owner_id, "role": "user", "department": "default"}
    other = {"id": other_id, "role": "user", "department": "default"}
    admin = {"id": other_id, "role": "admin", "department": "default"}

    check("上传者能看到 error", DocumentOut.from_row(row, owner).error is not None)
    check("其他人看不到 error", DocumentOut.from_row(row, other).error is None)
    check("管理员能看到 error", DocumentOut.from_row(row, admin).error is not None)
    check("error 文案不含内部细节", not leaks(row["error"]), f"leaked={leaks(row['error'])}")


async def main() -> int:
    part_a_and_b()
    part_d()
    await part_c()
    print("-" * 60)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
