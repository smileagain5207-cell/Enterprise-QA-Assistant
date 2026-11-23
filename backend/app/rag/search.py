"""混合检索：BM25 关键词 + 向量语义，RRF 融合，可选重排。

检索后端有两种可能：
  1. pg_search（ParadeDB，Tantivy 实现的真 BM25，pdb.jieba 中文分词）
  2. tsvector（jieba 分词 + ts_rank_cd，PG 原生回退路径）
启动时由 db.ensure_schema 探测决定。
"""

from __future__ import annotations

import asyncio
import logging
import re

import asyncpg
import httpx

from ..config import settings
from ..db import get_pool, score_fn, search_backend
from ..acl import visibility_sql
from ..metrics import SEARCH_TOTAL, SEARCH_LATENCY
from .embedder import get_embedder

log = logging.getLogger(__name__)

# Tantivy 查询语法里的特殊字符，直接透传会报 parse error
_QUERY_SPECIAL = re.compile(r'[+\-=&|><!(){}\[\]^"~*?:\\/]')


def _sanitize_query(query: str) -> str:
    return " ".join(_QUERY_SPECIAL.sub(" ", query).split())


def segment(text: str) -> str:
    """jieba 分词，写入 content_seg 供 tsvector 使用。"""
    import jieba

    return " ".join(jieba.cut_for_search(text))


def _vec_literal(vec: list[float]) -> str:
    return "[" + ",".join(f"{x:.6f}" for x in vec) + "]"


_SELECT_COLS = "c.id, c.doc_id, c.seq, c.heading, c.content, c.page_from, c.page_to"


def _acl_args(user: dict | None) -> list:
    """ACL 参数：管理员标志、用户 id、所属部门。"""
    if not user:
        return [False, "00000000-0000-0000-0000-000000000000", ""]
    return [
        user.get("role") == "admin",
        user["id"],
        user.get("department") or "default",
    ]


def _acl_cond(start: int) -> str:
    """返回占位符从 start 开始的可见性条件（引用 documents 别名 d）。"""
    return visibility_sql(f"${start}", f"${start+1}", f"${start+2}", prefix="d")


async def _bm25_search(conn: asyncpg.Connection, query: str, limit: int, user: dict | None) -> list[dict]:
    acl_args = _acl_args(user)
    if search_backend() == "pg_search":
        # 关键：索引侧用 pdb.jieba 分词，检索侧也必须传「已分词」的串。
        # 否则整句中文会被当成一个 token，命中数为 0（关键词那一路等于废掉）。
        cleaned = _sanitize_query(segment(query))
        if cleaned:
            sql = (
                f"SELECT {_SELECT_COLS}, {score_fn()}(c.id) AS score FROM chunks c "
                "JOIN documents d ON d.id = c.doc_id "
                f"WHERE c.content @@@ $1 AND {_acl_cond(2)} "
                "ORDER BY score DESC LIMIT $5"
            )
            try:
                rows = await conn.fetch(sql, cleaned, *acl_args, limit)
                return [dict(r) for r in rows]
            except Exception as exc:  # noqa: BLE001
                log.warning("pg_search 查询失败，本次回退 tsvector：%s", str(exc).splitlines()[0])

    seg = segment(query)
    if not seg.strip():
        return []
    sql = (
        f"SELECT {_SELECT_COLS}, "
        "ts_rank_cd(to_tsvector('simple', c.content_seg), plainto_tsquery('simple', $1)) AS score "
        "FROM chunks c JOIN documents d ON d.id = c.doc_id "
        f"WHERE to_tsvector('simple', c.content_seg) @@ plainto_tsquery('simple', $1) AND {_acl_cond(2)} "
        "ORDER BY score DESC LIMIT $5"
    )
    rows = await conn.fetch(sql, seg, *acl_args, limit)
    return [dict(r) for r in rows]


async def _vector_search(conn: asyncpg.Connection, vec_literal: str, limit: int, user: dict | None) -> list[dict]:
    acl_args = _acl_args(user)
    sql = (
        f"SELECT {_SELECT_COLS}, 1 - (c.embedding <=> $1::vector) AS score FROM chunks c "
        "JOIN documents d ON d.id = c.doc_id "
        f"WHERE {_acl_cond(2)} "
        "ORDER BY c.embedding <=> $1::vector LIMIT $5"
    )
    rows = await conn.fetch(sql, vec_literal, *acl_args, limit)
    return [dict(r) for r in rows]


def _rrf_fuse(bm25_rows: list[dict], vector_rows: list[dict], k: int) -> list[dict]:
    """Reciprocal Rank Fusion：score = Σ 1/(k + rank)。"""
    fused: dict[int, dict] = {}

    for rank, row in enumerate(bm25_rows, start=1):
        item = fused.setdefault(row["id"], {**row, "rrf": 0.0, "bm25_rank": None, "vector_rank": None})
        item["rrf"] += 1.0 / (k + rank)
        item["bm25_rank"] = rank

    for rank, row in enumerate(vector_rows, start=1):
        item = fused.setdefault(row["id"], {**row, "rrf": 0.0, "bm25_rank": None, "vector_rank": None})
        item["rrf"] += 1.0 / (k + rank)
        item["vector_rank"] = rank

    return sorted(fused.values(), key=lambda x: x["rrf"], reverse=True)


async def _rerank(query: str, candidates: list[dict], top_n: int) -> list[dict]:
    """调用 OpenAI 兼容的 /rerank 接口（如 BAAI/bge-reranker-v2-m3）。失败则原序返回。"""
    if not settings.rerank_enabled or len(candidates) <= 1:
        return candidates

    documents = [c["content"][:2000] for c in candidates]
    payload = {
        "model": settings.rerank_model,
        "query": query,
        "documents": documents,
        "top_n": min(top_n, len(documents)),
        "return_documents": False,
    }
    try:
        async with httpx.AsyncClient(
            base_url=settings.rerank_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.rerank_api_key}"},
            timeout=30.0,
        ) as client:
            resp = await client.post("/rerank", json=payload)
            resp.raise_for_status()
            results = resp.json().get("results", [])
        ordered = []
        for item in sorted(results, key=lambda r: r.get("relevance_score", 0), reverse=True):
            idx = item.get("index")
            if isinstance(idx, int) and 0 <= idx < len(candidates):
                row = dict(candidates[idx])
                row["rerank_score"] = item.get("relevance_score")
                ordered.append(row)
        return ordered or candidates
    except Exception as exc:  # noqa: BLE001
        log.warning("重排调用失败，跳过：%s", exc)
        return candidates


async def hybrid_search(query: str, top_k_final: int | None = None, user: dict | None = None) -> list[dict]:
    """返回融合后的切片列表（含文件名、命中来源、分数）。user 为空时 fail-closed 返回空。"""
    if user is None:
        return []
    top_k_final = top_k_final or settings.top_k_final
    query = (query or "").strip()
    if not query:
        return []

    pool = get_pool()
    import time

    _t0 = time.perf_counter()
    vec_literal = _vec_literal(await get_embedder().embed_one(query))

    async with pool.acquire() as conn_bm, pool.acquire() as conn_vec:
        bm_res, vec_res = await asyncio.gather(
            _bm25_search(conn_bm, query, settings.top_k_bm25, user),
            _vector_search(conn_vec, vec_literal, settings.top_k_vector, user),
            return_exceptions=True,
        )

    bm25_rows: list[dict] = []
    vector_rows: list[dict] = []
    if isinstance(bm_res, Exception):
        log.error("BM25 检索失败：%s", bm_res)
    else:
        bm25_rows = bm_res
    if isinstance(vec_res, Exception):
        log.error("向量检索失败：%s", vec_res)
    else:
        vector_rows = vec_res

    if not bm25_rows and not vector_rows:
        SEARCH_TOTAL.labels("empty").inc()
        SEARCH_LATENCY.observe(time.perf_counter() - _t0)
        return []

    SEARCH_TOTAL.labels("hit").inc()
    SEARCH_LATENCY.observe(time.perf_counter() - _t0)

    fused = _rrf_fuse(bm25_rows, vector_rows, settings.rrf_k)
    candidates = fused[: max(settings.rerank_top_n, top_k_final)]
    candidates = await _rerank(query, candidates, top_k_final)
    candidates = candidates[:top_k_final]

    # 补上文件名，便于展示引用（同样受 ACL 限制，防御性）
    acl_args = _acl_args(user)
    async with pool.acquire() as conn:
        doc_ids = list({row["doc_id"] for row in candidates})
        docs = await conn.fetch(
            f"SELECT d.id, d.filename, d.ext FROM documents d "
            f"WHERE d.id = ANY($1::uuid[]) AND {_acl_cond(2)}",
            doc_ids,
            *acl_args,
        )
    doc_map = {d["id"]: d for d in docs}

    for row in candidates:
        doc = doc_map.get(row["doc_id"], {})
        row["filename"] = doc.get("filename", "未知文件")
        row["ext"] = doc.get("ext", "")

    return candidates


def build_citations(rows: list[dict]) -> list[dict]:
    """给前端用的引用列表。"""
    citations = []
    for i, row in enumerate(rows, start=1):
        page_from, page_to = row.get("page_from"), row.get("page_to")
        if page_from and page_to and page_to != page_from:
            loc = f"第 {page_from}-{page_to} 页"
        elif page_from:
            loc = f"第 {page_from} 页"
        else:
            loc = ""
        citations.append(
            {
                "index": i,
                "chunk_id": row["id"],
                "doc_id": str(row["doc_id"]),
                "filename": row["filename"],
                "heading": row.get("heading") or "",
                "location": loc,
                "snippet": row["content"][:300],
                "bm25_rank": row.get("bm25_rank"),
                "vector_rank": row.get("vector_rank"),
                "rrf": round(row.get("rrf", 0.0), 5),
            }
        )
    return citations
