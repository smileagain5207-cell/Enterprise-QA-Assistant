"""检索评测：确定性指标（Recall@k / MRR / nDCG）+ ragas（LLM judge）双层口径。

为什么不只用 ragas：
  ragas 的 context_recall / context_precision 走 LLM 判分，判分本身有抖动，
  且「模型说这份切片包含答案」和「这份切片来自正确的那份文件」是两件事。
  所以先算一层**确定性的、可复现的**命中率，再用 ragas 补一层语义判断，
  两层数字对不齐的地方恰恰是值得人看的地方。

指标口径（写清楚，否则数字没法比）：
  * 判对以「来源组」为单位：同一份数据的 xlsx 与导出 pdf 属于同一组，
    命中任一格式都算命中（否则同一答案被算成两次机会，召回率虚高）。
  * 命中 = 文档组正确 且 切片正文包含全部锚点（金额/箱型等，空白归一化后包含即算）。
    锚点是标题里的「正确文件名 + 数字」组合，所以「数字撞号」不能蒙对。
  * Recall@k：单跳题 k 内有命中即为 1；多跳题按「两个来源都进 k」才算 1，否则记 0（另报部分命中率）。
  * MRR@k：多跳题取「最后一个命中来源的名次」的倒数，保证两份都在前面才给高分。
  * nDCG@k：二值相关性，理想 DCG 按期望来源数计算。
  * 默认 k=6，与线上 TOP_K_FINAL 对齐；同时报 @1 / @3。

用法：
  python scripts/eval_retrieval.py ingest              # 建表 + 把 _eval/corpus 灌进 rag_eval 库
  python scripts/eval_retrieval.py run                 # 三路消融（hybrid / bm25 / vector）
  python scripts/eval_retrieval.py run --ragas         # 追加 ragas 判分（花钱、慢）
  python scripts/eval_retrieval.py all --ragas         # 一条龙
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKEND = ROOT / "backend"
EVAL = ROOT / "_eval"
CORPUS = EVAL / "corpus"
GOLDEN = EVAL / "golden.json"
sys.path.insert(0, str(BACKEND))
sys.stdout.reconfigure(encoding="utf-8")


def _env_value(key: str, default: str = "") -> str:
    """.env 里读一个值（脚本要在 import app 之前定好 DATABASE_URL）。"""
    env_file = ROOT / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(key + "="):
                return line.split("=", 1)[1].strip()
    return default


# 评测库与线上库物理隔离：同一 PG 实例、不同 database，不碰你现有的 rag 库
EVAL_DB = os.environ.get("EVAL_DATABASE_URL") or (
    f"postgresql://{_env_value('POSTGRES_USER', 'rag')}:{_env_value('POSTGRES_PASSWORD', 'rag')}"
    f"@localhost:5432/rag_eval"
)
os.environ["DATABASE_URL"] = EVAL_DB
# 独立 redis db，避免把线上检索缓存冲掉
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/1")
# 评测期间关缓存：否则第二轮 ablation 全命中缓存，比的是缓存不是检索
os.environ["SEARCH_CACHE_TTL"] = "0"

ADMIN = {"id": uuid.UUID(int=1), "role": "admin", "department": "default"}
K_DEFAULT = 6


# ══════════════════════════════════════════════════════════════
# 灌语料
# ══════════════════════════════════════════════════════════════
async def cmd_ingest() -> None:
    from app.db import create_pool, ensure_schema, set_pool
    from app.migrate import run_migrations
    from app.rag.indexer import index_document

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    docs = golden["docs"]

    pool = await create_pool()
    set_pool(pool)  # 与 app/main.py 一致：indexer 走全局池
    # 顺序与 app/main.py 一致：先建基础表（schema.sql），再跑增量迁移
    await ensure_schema(pool)
    await run_migrations(pool)

    async with pool.acquire() as conn:
        await conn.execute("TRUNCATE chunks, documents RESTART IDENTITY CASCADE")

    t0 = time.perf_counter()
    ok = failed = 0
    for i, d in enumerate(docs, start=1):
        path = Path(d["path"])
        raw = path.read_bytes()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                "INSERT INTO documents (filename, ext, mime, size_bytes, sha256, stored_path, "
                "department, classification, status) "
                "VALUES ($1,$2,$3,$4,$5,$6,$7,1,'queued') RETURNING id",
                d["filename"],
                path.suffix.lower(),
                "",
                len(raw),
                hashlib.sha256(raw).hexdigest(),
                str(path),
                d["department"],
            )
        try:
            await index_document(row["id"])
            ok += 1
            print(f"  [{i}/{len(docs)}] {d['filename']}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  [{i}/{len(docs)}] ✗ {d['filename']}：{exc.__class__.__name__} {exc}")

    async with pool.acquire() as conn:
        stat = await conn.fetchrow(
            "SELECT count(*) AS docs, "
            "(SELECT count(*) FROM chunks) AS chunks, "
            "count(*) FILTER (WHERE status='failed') AS bad FROM documents"
        )
    print(
        f"\n灌库完成：成功 {ok} / 失败 {failed}；库内 {stat['docs']} 文档 · {stat['chunks']} 切片 · "
        f"失败 {stat['bad']}；耗时 {time.perf_counter() - t0:.1f}s"
    )
    print(f"库：{EVAL_DB.rsplit('/', 1)[-1]}")


# ══════════════════════════════════════════════════════════════
# 检索
# ══════════════════════════════════════════════════════════════
def _norm(text: str) -> str:
    """判命中用的归一化：抹掉所有空白，全角箭头/破折号统一，数字与单位之间的空隙也抹掉。"""
    t = re.sub(r"\s+", "", text or "")
    for a, b in (("→", ""), ("—", ""), ("-", ""), ("：", ""), (":", ""), ("，", ""), (",", "")):
        t = t.replace(a, b)
    return t


class _EmbedCache:
    """同一个 query 在 hybrid / vector 两路里只向嵌入服务要一次向量。

    评测 113 题 × 2 路 = 226 次远程 embedding，缓存后正好砍一半，也避免被限流。
    """

    def __init__(self, inner) -> None:
        self.inner = inner
        self.cache: dict[str, list[float]] = {}
        self.calls = 0

    async def embed_one(self, text: str) -> list[float]:
        key = hashlib.sha1(text.encode("utf-8")).hexdigest()
        if key not in self.cache:
            self.cache[key] = await self.inner.embed_one(text)
            self.calls += 1
        return self.cache[key]

    async def embed(self, texts: list[str]) -> list[list[float]]:
        return [await self.embed_one(t) for t in texts]


async def _load_doc_names(pool) -> dict:
    rows = await pool.fetch("SELECT id, filename FROM documents")
    return {str(r["id"]): r["filename"] for r in rows}


async def retrieve(query: str, k: int, mode: str, pool, names: dict, cache: _EmbedCache) -> list[dict]:
    from app.rag import search as S
    from app.rag.search import _acl_args  # noqa: F401  (确保模块已加载)

    if mode == "hybrid":
        rows = await S.hybrid_search(query, top_k_final=k, user=ADMIN)
        return [{"filename": r.get("filename") or names.get(str(r["doc_id"]), ""), "content": r["content"]} for r in rows]

    if mode == "bm25":
        async with pool.acquire() as conn:
            rows = await S._bm25_search(conn, query, k, ADMIN)
    else:  # vector
        vec = S._vec_literal(await cache.embed_one(query))
        async with pool.acquire() as conn:
            rows = await S._vector_search(conn, vec, k, ADMIN)
    return [{"filename": names.get(str(r["doc_id"]), ""), "content": r["content"]} for r in rows]


# ══════════════════════════════════════════════════════════════
# 判分
# ══════════════════════════════════════════════════════════════
def _metrics(ranks: list[int | None]) -> dict:
    """把每个期望来源的名次换算成 hit / partial / rr / ndcg。"""
    import math

    n = len(ranks)
    found = [r for r in ranks if r]
    if n == 1:
        full = 1.0 if ranks[0] else 0.0
        partial = full
        rr = 1.0 / ranks[0] if ranks[0] else 0.0
        dcg = (1.0 / math.log2(1 + ranks[0])) if ranks[0] else 0.0
    else:
        full = 1.0 if len(found) == n else 0.0
        partial = len(found) / n
        rr = 1.0 / max(found) if len(found) == n else 0.0
        dcg = sum(1.0 / math.log2(1 + r) for r in found)
    idcg = sum(1.0 / math.log2(1 + i) for i in range(1, n + 1))
    return {"hit": full, "partial": partial, "rr": rr, "ndcg": dcg / idcg if idcg else 0.0}


def score_question(question: dict, rows: list[dict], group_of: dict, k: int) -> dict:
    """两种口径同时算，因为它们回答的是两个不同的问题。

    answerable（主口径）：LLM 拿到的是 top-k 的**并集**，所以只要「同一来源组的若干个切片」
        拼起来覆盖了全部锚点，就算这一来源可用。名次取「覆盖完成的那一片」的名次。
        合同被切成「主体 / 金额 / 付款 / 其他」四片时，这种口径才是真实可回答性。
    strict（参考口径）：单片必须同时含文档标识与锚点。更严，用于观察「一片到位」的比例，
        也方便和只看命中率的直觉对齐。
    """
    expected = question["expected"]

    def union_rank(exp: dict) -> int | None:
        acc: list[str] = []
        for i, row in enumerate(rows[:k]):
            if group_of.get(row["filename"]) != exp["group"]:
                continue
            acc.append(row["content"])
            if all(_norm(t) in _norm("".join(acc)) for t in exp["must_contain"]):
                return i + 1
        return None

    def strict_rank(exp: dict) -> int | None:
        for i, row in enumerate(rows[:k]):
            if group_of.get(row["filename"]) != exp["group"]:
                continue
            body = _norm(row["content"])
            if all(_norm(t) in body for t in exp["must_contain"]):
                return i + 1
        return None

    union_ranks = [union_rank(e) for e in expected]
    strict_ranks = [strict_rank(e) for e in expected]
    return {
        "ranks": union_ranks,
        "strict_ranks": strict_ranks,
        "answerable": _metrics(union_ranks),
        "strict": _metrics(strict_ranks),
    }


def aggregate(per_q: list[dict], questions: list[dict], k: int) -> dict:
    def _agg(subset: list[dict]) -> dict:
        if not subset:
            return {}
        n = len(subset)
        out = {"n": n}
        for tag, key in (("ans", "answerable"), ("strict", "strict")):
            out[f"{tag}_recall"] = round(sum(x[key]["hit"] for x in subset) / n, 4)
            out[f"{tag}_mrr"] = round(sum(x[key]["rr"] for x in subset) / n, 4)
            out[f"{tag}_ndcg"] = round(sum(x[key]["ndcg"] for x in subset) / n, 4)
            out[f"{tag}_partial"] = round(sum(x[key]["partial"] for x in subset) / n, 4)
        return out

    by_type: dict[str, list[dict]] = {}
    for q, s in zip(questions, per_q):
        by_type.setdefault(q["type"], []).append(s)
    return {"overall": _agg(per_q), "by_type": {t: _agg(v) for t, v in by_type.items()}}


# ══════════════════════════════════════════════════════════════
# ragas（LLM judge）
# ══════════════════════════════════════════════════════════════
def run_ragas(records: list[dict], limit: int | None) -> dict:
    """用 ragas 的 context_recall / context_precision 复核同一批检索结果。

    judge 走项目自己的 LLM（opencode 网关），所以要带上 x-opencode-session 头。
    """
    from app.config import settings
    from langchain_openai import ChatOpenAI
    from ragas import EvaluationDataset, RunConfig, SingleTurnSample, evaluate
    from ragas.llms import LangchainLLMWrapper
    from ragas.metrics import LLMContextPrecisionWithReference, LLMContextRecall

    headers = {"x-opencode-session": str(uuid.uuid4())} if "opencode" in settings.llm_base_url else {}
    llm = ChatOpenAI(
        model=settings.llm_model,
        base_url=settings.llm_base_url,
        api_key=settings.llm_api_key,
        temperature=0.0,
        timeout=120,
        default_headers=headers,
    )
    judge = LangchainLLMWrapper(llm)

    subset = records[:limit] if limit else records
    samples = [
        SingleTurnSample(
            user_input=r["question"],
            retrieved_contexts=r["contexts"],
            reference=r["reference"],
        )
        for r in subset
    ]
    ds = EvaluationDataset(samples=samples)
    metrics = [LLMContextRecall(llm=judge), LLMContextPrecisionWithReference(llm=judge)]
    # judge 走公网网关，默认 16 并发会打到超时；降到 6 并发、单请求 180s、重试 3 次
    cfg = RunConfig(max_workers=6, timeout=180, max_retries=3)
    result = evaluate(ds, metrics=metrics, show_progress=True, raise_exceptions=False, run_config=cfg)
    df = result.to_pandas()
    out = {}
    for col in ("context_recall", "llm_context_precision_with_reference"):
        if col in df.columns:
            out[col] = round(float(df[col].astype(float).mean()), 4)
    out["n"] = len(subset)
    out["judge"] = settings.llm_model
    return out


# ══════════════════════════════════════════════════════════════
# 跑评测
# ══════════════════════════════════════════════════════════════
async def cmd_run(k: int, do_ragas: bool, ragas_limit: int | None, modes: list[str]) -> dict:
    from app.db import create_pool, ensure_schema, set_pool
    from app.rag import search as S
    from app.rag.embedder import get_embedder

    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    questions = golden["questions"]
    group_of = {d["filename"]: d["group"] for d in golden["docs"]}

    pool = await create_pool()
    set_pool(pool)
    await ensure_schema(pool)
    names = await _load_doc_names(pool)
    cache = _EmbedCache(get_embedder())
    # hybrid 内部直接调 get_embedder()，换成带缓存的包装，省一半 embedding
    S.get_embedder = lambda: cache  # type: ignore[assignment]

    report: dict = {
        "k": k,
        "db": EVAL_DB.rsplit("/", 1)[-1],
        "corpus_docs": len(golden["docs"]),
        "questions": len(questions),
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "runs": {},
    }

    for mode in modes:
        t0 = time.perf_counter()
        per_q: list[dict] = []
        records: list[dict] = []
        for i, q in enumerate(questions, start=1):
            rows = await retrieve(q["question"], k, mode, pool, names, cache)
            s = score_question(q, rows, group_of, k)
            per_q.append(s)
            if mode == modes[0]:
                records.append(
                    {
                        "id": q["id"],
                        "type": q["type"],
                        "question": q["question"],
                        "reference": q.get("reference", ""),
                        "contexts": [r["content"][:1200] for r in rows],
                        "hit": s["answerable"]["hit"],
                        "ranks": s["ranks"],
                        "strict_hit": s["strict"]["hit"],
                        "strict_ranks": s["strict_ranks"],
                    }
                )
            if i % 20 == 0:
                print(f"    {mode}: {i}/{len(questions)}")
        elapsed = time.perf_counter() - t0
        agg = aggregate(per_q, questions, k)
        agg["elapsed_s"] = round(elapsed, 1)
        report["runs"][mode] = agg
        o = agg["overall"]
        print(
            f"  {mode:7s} 可回答 Recall@{k}={o['ans_recall']:.3f} MRR@6={o['ans_mrr']:.3f} "
            f"nDCG@6={o['ans_ndcg']:.3f} | 单片到位 Recall@6={o['strict_recall']:.3f} "
            f"({elapsed:.0f}s)"
        )
        if mode == modes[0]:
            report["_records"] = records

    report["embedding_calls"] = cache.calls

    if do_ragas:
        print("\n      ragas 判分中（LLM judge，慢且花钱）…")
        report["ragas"] = run_ragas(report["_records"], ragas_limit)
        print(f"      {report['ragas']}")

    records = report.pop("_records")
    (EVAL / "result.json").write_text(
        json.dumps({**report, "records": records}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_markdown(report, records)
    return report


def write_markdown(report: dict, records: list[dict]) -> None:
    k = report["k"]
    lines = [
        "# 检索评测报告",
        "",
        f"- 生成时间：{report['generated_at']}",
        f"- 语料：{report['corpus_docs']} 份文档（`scripts/make_eval_corpus.py` 可重建）",
        f"- 标注：{report['questions']} 题（编号型 / 语义型 / 多跳型）",
        f"- 口径：k={k}，以「来源组 + 正文锚点」判命中，PDF 与 xlsx 同一份数据算同组",
        f"- 评测库：`{report['db']}`（与线上库物理隔离）",
        f"- 嵌入调用：{report.get('embedding_calls')} 次（同 query 缓存后只算一次）",
        "",
        "## 主结果",
        "",
        "主口径 answerable：top-k 内同一来源组的切片**并集**覆盖全部锚点即算命中（= LLM 实际能读到）；",
        "",
        f"| 检索方式 | Recall@{k} | MRR@{k} | nDCG@{k} | 单片到位 Recall@{k} | 题量 | 耗时 |",
        "|---|---|---|---|---|---|---|",
    ]
    for mode, agg in report["runs"].items():
        o = agg["overall"]
        lines.append(
            f"| {mode} | {o['ans_recall']:.3f} | {o['ans_mrr']:.3f} | {o['ans_ndcg']:.3f} | "
            f"{o['strict_recall']:.3f} | {o['n']} | {agg['elapsed_s']:.0f}s |"
        )

    lines += [
        "",
        "## 分题型（answerable 口径）",
        "",
        f"| 题型 | 方式 | Recall@{k} | MRR@{k} | nDCG@{k} | 题量 |",
        "|---|---|---|---|---|---|",
    ]
    for mode, agg in report["runs"].items():
        for t, o in agg["by_type"].items():
            lines.append(
                f"| {t} | {mode} | {o['ans_recall']:.3f} | {o['ans_mrr']:.3f} | "
                f"{o['ans_ndcg']:.3f} | {o['n']} |"
            )

    if report.get("ragas"):
        r = report["ragas"]
        lines += [
            "",
            "## ragas（LLM judge）",
            "",
            f"judge 模型：`{r.get('judge')}`，样本 {r.get('n')} 题。",
            "",
            "| 指标 | 值 |",
            "|---|---|",
            f"| context_recall | {r.get('context_recall', 'n/a')} |",
            f"| context_precision（with reference） | {r.get('llm_context_precision_with_reference', 'n/a')} |",
        ]

    miss = [x for x in records if not x["hit"]]
    if miss:
        lines += [
            "",
            f"## 失败样例（answerable 口径下 {len(miss)} 题未命中）",
            "",
            "| id | 题型 | 问题 | 名次 |",
            "|---|---|---|---|",
        ]
        for m in miss[:40]:
            lines.append(f"| {m['id']} | {m['type']} | {m['question'][:46]} | {m['ranks']} |")

    (EVAL / "report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"\n报告：{EVAL / 'report.md'}\n明细：{EVAL / 'result.json'}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["ingest", "run", "all"])
    ap.add_argument("--k", type=int, default=K_DEFAULT)
    ap.add_argument("--ragas", action="store_true", help="追加 ragas 判分（花钱，慢）")
    ap.add_argument("--ragas-limit", type=int, default=None, help="ragas 只跑前 N 题")
    ap.add_argument("--modes", default="hybrid,bm25,vector")
    args = ap.parse_args()

    if args.cmd in ("ingest", "all"):
        asyncio.run(cmd_ingest())
    if args.cmd in ("run", "all"):
        modes = [m.strip() for m in args.modes.split(",") if m.strip()]
        asyncio.run(cmd_run(args.k, args.ragas, args.ragas_limit, modes))


if __name__ == "__main__":
    main()
