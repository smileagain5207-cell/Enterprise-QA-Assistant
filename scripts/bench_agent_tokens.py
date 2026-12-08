"""对比「单步工具循环」与「显式计划 + 缓存」的 token 消耗。

口径：
  * 同一批问题、同一份知识库、同一个模型；
  * legacy = rag/agent.py 的工具循环（每轮重发完整上下文，最多 2 轮）；
  * dag    = rag/analyst.py 的计划执行（结论回灌 + 步骤缓存第二次命中）；
  * token 取上游返回的 usage（prompt + completion），不是估算。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
sys.stdout.reconfigure(encoding="utf-8")

import asyncpg  # noqa: E402

from app.compute.tool import COMPUTE_TOOL, adispatch  # noqa: E402
from app.config import settings  # noqa: E402
from app.rag.agent import answer_stream  # noqa: E402
from app.rag.analyst import answer_with_plan, visible_doc_ids  # noqa: E402
from app.rag.search import hybrid_search  # noqa: E402
from app.tables.tool import RATE_TOOL, run_rate_query  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
env: dict[str, str] = {}
for line in (ROOT / ".env").read_text(encoding="utf-8").splitlines():
    if "=" in line and not line.lstrip().startswith("#"):
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip()

DSN = (f"postgresql://{env.get('POSTGRES_USER', 'rag')}:{env.get('POSTGRES_PASSWORD', 'rag')}"
       f"@localhost:5432/{env.get('POSTGRES_DB', 'rag')}")

QUESTIONS = [
    "这些运价表里 40HQ 一共多少条？加起来多少钱？",
    "上海到洛杉矶 40HQ 多少钱？有效期到什么时候？",
    "这些运价表里 20GP 最低和最高价分别是多少？",
    "把 128400 和 96000 按 6% 算税额合计，用工具算",
]


async def legacy_tokens(pool, user, question: str) -> dict:
    usage: dict = {}
    rows = await hybrid_search(question, settings.top_k_final, user=user, filters=None)
    doc_ids = await visible_doc_ids(pool, user)

    async def rate(_name, args):
        return await run_rate_query(pool, doc_ids, args)

    def on_usage(u):
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            v = (u or {}).get(k)
            if isinstance(v, (int, float)):
                usage[k] = usage.get(k, 0) + int(v)

    tools = [COMPUTE_TOOL, RATE_TOOL]
    dispatchers = {"run_compute": adispatch, "query_rate_table": rate}
    async for _ in answer_stream(question, rows, None, on_usage=on_usage,
                                 extra_tools=[RATE_TOOL], dispatchers=dispatchers):
        pass
    return usage


async def dag_tokens(pool, user, question: str, *, warm: bool) -> dict:
    usage: dict = {}
    doc_ids = await visible_doc_ids(pool, user)

    async def rate(_name, args):
        return await run_rate_query(pool, doc_ids, args)

    def on_usage(u):
        for k, v in (u or {}).items():
            usage[k] = usage.get(k, 0) + int(v or 0)

    async for _ in answer_with_plan(question, None, pool=pool, user=user,
                                    rate_dispatcher=rate, on_usage=on_usage):
        pass
    return usage


async def main() -> int:
    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4)
    # hybrid_search 通过 app.db.get_pool() 取池，基准脚本先把它注进去
    from app import db as app_db

    app_db._pool = pool
    user_row = await pool.fetchrow("SELECT id, role, department FROM users WHERE role='admin' LIMIT 1")
    user = {"id": str(user_row["id"]), "role": user_row["role"], "department": user_row["department"]}

    rows = []
    print(f"{'问题':<30}{'legacy':<12}{'dag(冷)':<12}{'dag(热)':<12}{'降幅'}")
    for q in QUESTIONS:
        legacy = await legacy_tokens(pool, user, q)
        cold = await dag_tokens(pool, user, q, warm=False)
        warm = await dag_tokens(pool, user, q, warm=True)

        def total(u):
            return int(u.get("prompt_tokens", 0)) + int(u.get("completion_tokens", 0))

        lt, ct, wt = total(legacy), total(cold), total(warm)
        drop = (lt - wt) / lt * 100 if lt else 0.0
        rows.append({"question": q, "legacy": lt, "dag_cold": ct, "dag_warm": wt, "drop_pct": round(drop, 1)})
        print(f"{q[:28]:<30}{lt:<12}{ct:<12}{wt:<12}{drop:.1f}%")

    avg_legacy = sum(r["legacy"] for r in rows) / len(rows)
    avg_dag = sum(r["dag_warm"] for r in rows) / len(rows)
    print(f"\n平均：legacy {avg_legacy:.0f} → dag {avg_dag:.0f} tokens，"
          f"降幅 {(avg_legacy - avg_dag) / avg_legacy * 100:.1f}%")
    (ROOT / "_samples" / "token_bench.json").write_text(
        json.dumps({"rows": rows, "avg_legacy": avg_legacy, "avg_dag": avg_dag}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    await pool.close()
    return 0


raise SystemExit(asyncio.run(main()))
