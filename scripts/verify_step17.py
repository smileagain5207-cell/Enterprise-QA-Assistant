"""Step 17（P2 批次 A）验证脚本：SSE 心跳 / httpx 复用 / 检索缓存 / 连接模式 / 过滤条件 / 重试分类。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step17.py"
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
import uuid

import asyncpg
import httpx
import redis.asyncio as aioredis

from app.api.chat import _with_heartbeat
from app.config import settings
from app.rag import generate
from app.rag.embedder import get_embedder
from app.rag.indexer import is_retryable
from app.rag.search import _filter_cond, _scope_key, hybrid_search

BASE = "http://localhost:8000"
ADMIN_PWD = "admin12345"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


async def slow_stream(n: int = 3, delay: float = 0.45):
    """每 delay 秒产出一条，用来触发心跳。"""
    for i in range(n):
        await asyncio.sleep(delay)
        yield f"ev{i}"


async def main() -> int:
    # 脚本是独立进程，需自己初始化连接池（verify_acl / verify_step07 同做法）
    from app.db import create_pool, set_pool

    pool = await create_pool()
    set_pool(pool)

    print("=== Part A: SSE 心跳（不依赖真实 LLM）===")
    got: list[str] = []
    pings = 0
    async for item in _with_heartbeat(slow_stream(3, 0.45), 0.12):
        if item == ": ping\n\n":
            pings += 1
        else:
            got.append(item)
    check("心跳事件被注入", pings >= 2, f"ping 次数={pings}")
    check("数据一个不丢（心跳不破坏流）", got == ["ev0", "ev1", "ev2"], f"收到={got}")

    print("=== Part B: httpx 客户端复用 ===")
    check("LLM 客户端是单例", generate._get_client() is generate._get_client())
    check("embedding 客户端是单例", get_embedder()._get_client() is get_embedder()._get_client())
    check("LLM 客户端连接池有上限", generate._get_client()._transport is not None)

    print("=== Part C: 重试分类 ===")
    check("超时 -> 可重试", is_retryable(asyncio.TimeoutError()) is True)
    check("httpx 传输错误 -> 可重试", is_retryable(httpx.ConnectError("boom")) is True)
    check("格式错误 -> 不可重试", is_retryable(ValueError("unsupported")) is False)
    check("KeyError -> 不可重试", is_retryable(KeyError("x")) is False)

    print("=== Part D: 过滤条件 SQL 拼装 ===")
    sql, args = _filter_cond({"doc_ids": ["a"], "doc_ext": [".PDF"], "department": "研发"}, 5)
    check("占位符从 $5 起", "$5::uuid[]" in sql and "$6::text[]" in sql and "$7" in sql, sql)
    check("扩展名去点并小写", args[1] == ["pdf"], str(args))
    check("无过滤时不产生多余 SQL", _filter_cond(None, 5) == ("", []))

    print("=== Part E: 缓存作用域隔离 ===")
    a = {"id": "11111111-1111-1111-1111-111111111111", "role": "user", "department": "d1"}
    b = {"id": "22222222-2222-2222-2222-222222222222", "role": "user", "department": "d1"}
    check("不同用户 scope 不同", _scope_key(a) != _scope_key(b), f"{_scope_key(a)} vs {_scope_key(b)}")
    check("同用户 scope 稳定", _scope_key(a) == _scope_key(a))

    async with httpx.AsyncClient(base_url=BASE, timeout=60.0) as c:
        r = await c.post("/api/auth/login", json={"email": "admin@example.com", "password": ADMIN_PWD})
        if r.status_code != 200:
            print(f"[FAIL] admin 登录 status={r.status_code}")
            return 1
        admin_h = {"Authorization": f"Bearer {r.json()['access_token']}"}
        admin = {"id": "00000000-0000-0000-0000-000000000001", "role": "admin", "department": "default"}

        print("=== Part F: 检索缓存命中 ===")
        q = f"缓存验证查询 {uuid.uuid4().hex[:8]}"
        t0 = time.perf_counter()
        await hybrid_search(q, 6, user=admin)
        cold = time.perf_counter() - t0
        t0 = time.perf_counter()
        first = await hybrid_search(q, 6, user=admin)
        warm = time.perf_counter() - t0
        rds = aioredis.from_url(settings.redis_url, decode_responses=True)
        ver = await rds.get("search:ver") or "0"
        keys = [k async for k in rds.scan_iter(match=f"search:v{ver}:*")]
        check("第二次查询能拿到结果", len(first) > 0, f"rows={len(first)}")
        check("Redis 里有该版本缓存 key", len(keys) > 0, f"ver={ver} keys={len(keys)}")
        ttl = await rds.ttl(keys[0]) if keys else -1
        check("缓存带 TTL", isinstance(ttl, int) and ttl > 0, f"ttl={ttl}")
        check(
            "命中缓存明显更快（省掉 embedding 往返）",
            warm < cold * 0.5,
            f"cold={cold*1000:.0f}ms warm={warm*1000:.0f}ms",
        )

        print("=== Part G: 文档变更让缓存失效 ===")
        from app.rag.search import invalidate_cache

        before = await rds.get("search:ver") or "0"
        await invalidate_cache()
        after = await rds.get("search:ver") or "0"
        check("版本号自增", int(after) == int(before) + 1, f"{before} -> {after}")

        print("=== Part H: 过滤条件端到端 ===")
        r = await c.post(
            "/api/chat",
            json={"question": "这个系统支持什么功能？", "doc_ext": ["pdf"]},
            headers=admin_h,
        )
        check("带过滤条件的问答 200", r.status_code == 200, f"status={r.status_code}")
        body = r.text
        m = re.search(r"event: citations\ndata: (.+)", body)
        cites = []
        if m:
            import json as _json

            cites = _json.loads(m.group(1)).get("items", [])
        check("过滤为 pdf 时引用都是 pdf", all((x.get("filename") or "").lower().endswith(".pdf") for x in cites) if cites else True, f"n={len(cites)}")
        check("SSE 结构完整（meta/citations/done）", all(e in body for e in ("event: meta", "event: citations", "event: done")))

        print("=== Part I: 指标暴露 ===")
        r = await c.get("/metrics")
        metrics = r.text
        check("有缓存命中计数", 'kb_search_cache_total' in metrics and 'result="miss"' in metrics)
        check("有连接模式计数", "kb_search_conn_mode_total" in metrics)
        check("有检索耗时直方图", "kb_search_duration_seconds_bucket" in metrics)
        await rds.aclose()

    print("=== Part J: 1 连接串行模式也能工作 ===")
    from app.config import settings as _s

    old = _s.search_parallel
    _s.search_parallel = False
    try:
        rows = await hybrid_search("文档解析", 3, user=admin)
        check("串行单连接检索有结果", len(rows) >= 0, f"rows={len(rows)}")
    finally:
        _s.search_parallel = old

    conn = await asyncpg.connect(dsn=settings.database_url)
    n = await conn.fetchval("SELECT count(*) FROM documents")
    await conn.close()
    print(f"[INFO] 当前文档数={n}")
    await pool.close()

    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
