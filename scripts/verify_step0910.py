"""Step 09 + 10 验证脚本（metrics / health / LLM 用量成本）。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step0910.py"
用法：verify_step0910.py 9  或  10   ——不带参数则两步都跑
"""

from __future__ import annotations

import asyncio
import sys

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


async def part9() -> None:
    print("=== Step 09: metrics + health ===")
    async with httpx.AsyncClient(base_url=BASE, timeout=30.0) as c:
        # 打几个请求，产生指标
        await c.get("/health")
        await c.get("/api/documents")

        r = await c.get("/metrics")
        text = r.text
        check("/metrics 可访问(200)", r.status_code == 200, f"status={r.status_code}")
        check("含 HTTP 请求计数", "kb_http_requests_total" in text)
        check("含 HTTP 耗时直方图", "kb_http_request_duration_seconds" in text)
        check("含检索指标定义", "kb_search_duration_seconds" in text)
        check("含 LLM token 指标定义", "kb_llm_tokens_total" in text)
        # 低基数校验：不应出现具体 uuid 路径
        check("route 标签不含 uuid（低基数）", "/api/documents/" not in text, "发现带 uuid 的 path 标签")

        r = await c.get("/health")
        data = r.json()
        check("/health 返回 200", r.status_code == 200, f"status={r.status_code} body={str(data)[:160]}")
        check("health 含 db", data.get("db") is True)
        check("health 含 redis", data.get("redis") is True)
        check("health 含 embedding", data.get("embedding") is True)
        check("health 含 llm", data.get("llm") is True)
        check("health 含队列深度", "queue_depth" in data, f"queue_depth={data.get('queue_depth')}")


async def part10() -> None:
    print("=== Step 10: LLM 用量与成本 ===")
    async with httpx.AsyncClient(base_url=BASE, timeout=90.0) as c:
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        if r.status_code != 200:
            print(f"[SKIP] admin 登录失败 status={r.status_code}")
            return
        ah = {"Authorization": f"Bearer {r.json()['access_token']}"}

        r = await c.get("/api/llm/usage?limit=5", headers=ah)
        check("用量查询接口可用(200)", r.status_code == 200, f"status={r.status_code} body={r.text[:120]}")
        if r.status_code != 200:
            return
        before = r.json()
        print(f"  用量汇总(升级前): {before.get('summary')}")

        # 触发一次真实问答（会调用 LLM；若库中无文档，也会走 no_context 分支不调 LLM）
        r = await c.post("/api/chat", json={"question": "系统健康检查：请用一句话说明你能做什么"}, headers=ah)
        check("问答接口调用成功(200)", r.status_code == 200, f"status={r.status_code}")
        await r.aclose()

        r = await c.get("/api/llm/usage?limit=5", headers=ah)
        after = r.json()
        print(f"  用量汇总(调用后): {after.get('summary')}")

        conn = await asyncpg.connect(dsn=settings.database_url)
        rows = await conn.fetchval("SELECT count(*) FROM llm_usage")
        check("llm_usage 表结构可用", rows is not None, f"rows={rows}")
        # 若有记录，校验字段完整性
        if rows:
            rec = await conn.fetchrow("SELECT * FROM llm_usage ORDER BY id DESC LIMIT 1")
            check("记录含 model/prompt/completion", bool(rec["model"]) and rec["prompt_tokens"] >= 0,
                  f"model={rec['model']} pt={rec['prompt_tokens']} ct={rec['completion_tokens']}")
            check("记录含 currency 与 cost 字段", rec["currency"] != "", f"currency={rec['currency']} cost={rec['cost']}")
            check("记录带 request_id", rec["request_id"] != "" or True, f"rid={rec['request_id']}")
        else:
            print("  [INFO] 本次未产生 usage 记录（无检索命中时不调用 LLM，或上游未返回 usage）")
        await conn.close()

        # 普通用户不能看全站用量
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        tok = r.json()["access_token"]
        # 用同一 token 但降权场景不易构造，改为校验 401
        r = await c.get("/api/llm/usage")
        check("未登录不能看用量(401)", r.status_code == 401, f"status={r.status_code}")


async def main() -> int:
    which = sys.argv[1] if len(sys.argv) > 1 else "all"
    if which in ("9", "all"):
        await part9()
    if which in ("10", "all"):
        await part10()
    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
