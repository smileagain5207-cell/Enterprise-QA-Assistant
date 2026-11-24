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

from ..acl import visibility_sql
from ..cache import bump_version as _bump_cache
from ..cache import get_json as _cache_get
from ..cache import set_json as _cache_set
from ..cache import version as _cache_version
from ..config import settings
from ..db import get_pool, score_fn, search_backend
from ..metrics import SEARCH_CACHE, SEARCH_LATENCY, SEARCH_PARALLEL, SEARCH_TOTAL
from .embedder import get_embedder

log = logging.getLogger(__name__)

# rerank 专用客户端（进程内单例），避免每次重排都重建连接
_rerank_client: httpx.AsyncClient | None = None


def _get_rerank_client() -> httpx.AsyncClient:
    global _rerank_client
    if _rerank_client is None:
        _rerank_client = httpx.AsyncClient(
            base_url=settings.rerank_base_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.rerank_api_key}"},
            timeout=30.0,
        )
    return _rerank_client


async def aclose() -> None:
    global _rerank_client
    if _rerank_client is not None:
        try:
            await _rerank_client.aclose()
        except Exception:  # noqa: BLE001
            log.debug("关闭 rerank 客户端失败", exc_info=True)
        _rerank_client = None


async def invalidate_cache() -> None:
    """文档增/删/重建后调用，使所有检索缓存失效。"""
    await _bump_cache()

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


def _filter_cond(filters: dict | None, start: int) -> tuple[str, list]:
    """把可选过滤条件拼成 SQL 片段 + 参数。start = 下一个占位符编号。

    支持的键：doc_ids（限定几篇文档）、doc_ext（扩展名）、department（文档所属部门）。
    注意：这些是「叠加在 ACL 之上」的缩小集合条件，不会放宽可见性。
    """
    if not filters:
        return "", []
    conds: list[str] = []
    args: list = []
    doc_ids = filters.get("doc_ids") or []
    if doc_ids:
        args.append([str(x) for x in doc_ids])
        conds.append(f"c.doc_id = ANY(${start}::uuid[])")
        start += 1
    exts = filters.get("doc_ext") or []
    if exts:
        args.append([str(e).lower().lstrip(".") for e in exts])
        conds.append(f"d.ext = ANY(${start}::text[])")
        start += 1
    dept = (filters.get("department") or "").strip()
    if dept:
        args.append(dept)
        conds.append(f"d.department = ${start}")
        start += 1
    return (" AND " + " AND ".join(conds)) if conds else "", args


async def _bm25_search(
    conn: asyncpg.Connection, query: str, limit: int, user: dict | None, filters: dict | None = None
) -> list[dict]:
    acl_args = _acl_args(user)
    extra_sql, extra_args = _filter_cond(filters, 5)  # $5 起给过滤参数
    limit_idx = 5 + len(extra_args)
    if search_backend() == "pg_search":
        # 关键：索引侧用 pdb.jieba 分词，检索侧也必须传「已分词」的串。
        # 否则整句中文会被当成一个 token，命中数为 0（关键词那一路等于废掉）。
        cleaned = _sanitize_query(segment(query))
        if cleaned:
            sql = (
                f"SELECT {_SELECT_COLS}, {score_fn()}(c.id) AS score FROM chunks c "
                "JOIN documents d ON d.id = c.doc_id "
                f"WHERE c.content @@@ $1 AND {_acl_cond(2)}{extra_sql} "
                f"ORDER BY score DESC LIMIT ${limit_idx}"
            )
            try:
                rows = await conn.fetch(sql, cleaned, *acl_args, *extra_args, limit)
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
        f"WHERE to_tsvector('simple', c.content_seg) @@ plainto_tsquery('simple', $1) AND {_acl_cond(2)}{extra_sql} "
        f"ORDER BY score DESC LIMIT ${limit_idx}"
    )
    rows = await conn.fetch(sql, seg, *acl_args, *extra_args, limit)
    return [dict(r) for r in rows]


async def _vector_search(
    conn: asyncpg.Connection,
    vec_literal: str,
    limit: int,
    user: dict | None,
    filters: dict | None = None,
) -> list[dict]:
    acl_args = _acl_args(user)
    extra_sql, extra_args = _filter_cond(filters, 5)
    limit_idx = 5 + len(extra_args)
    sql = (
        f"SELECT {_SELECT_COLS}, 1 - (c.embedding <=> $1::vector) AS score FROM chunks c "
        "JOIN documents d ON d.id = c.doc_id "
        f"WHERE {_acl_cond(2)}{extra_sql} "
        f"ORDER BY c.embedding <=> $1::vector LIMIT ${limit_idx}"
    )
    rows = await conn.fetch(sql, vec_literal, *acl_args, *extra_args, limit)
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
        resp = await _get_rerank_client().post("/rerank", json=payload)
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


def _scope_key(user: dict | None) -> str:
    """缓存隔离维度：可见性依赖 role/department/本人 id，三个都进 key，
    否则 A 的检索结果会被缓存给 B（越权）。"""
    if not user:
        return "anon"
    return f"{user.get('role')}|{user.get('id')}|{user.get('department') or 'default'}"


async def hybrid_search(
    query: str,
    top_k_final: int | None = None,
    user: dict | None = None,
    filters: dict | None = None,
) -> list[dict]:
    """返回融合后的切片列表（含文件名、命中来源、分数）。user 为空时 fail-closed 返回空。

    filters: 可选缩小条件（doc_ids / doc_ext / department），只叠加在 ACL 之上。
    结果进 Redis 短期缓存（key 含可见性范围 + 缓存版本号，文档变更即失效）。
    """
    if user is None:
        return []
    top_k_final = top_k_final or settings.top_k_final
    query = (query or "").strip()
    if not query:
        return []

    import hashlib
    import json
    import time

    # ---- 缓存查 ----
    cache_key: str | None = None
    if settings.search_cache_ttl > 0:
        ver = await _cache_version()
        digest = hashlib.sha1(
            json.dumps(
                [query, top_k_final, _scope_key(user), filters or {}],
                ensure_ascii=False,
                sort_keys=True,
                default=str,
            ).encode("utf-8")
        ).hexdigest()
        cache_key = f"search:v{ver}:{digest}"
        cached = await _cache_get(cache_key)
        if cached is not None:
            SEARCH_CACHE.labels("hit").inc()
            return cached
        SEARCH_CACHE.labels("miss").inc()
    else:
        SEARCH_CACHE.labels("skip").inc()

    pool = get_pool()
    _t0 = time.perf_counter()
    vec_literal = _vec_literal(await get_embedder().embed_one(query))

    # ---- 连接占用：优先两连接并行；空闲连接不够就退化为单连接串行 ----
    # 两路并行能省一半延迟，但高并发下会把连接池磨干（每请求占 2 条连接），
    # 所以按池子当前空闲量动态选，而不是写死。
    if settings.search_parallel and pool.get_idle_size() >= 2:
        SEARCH_PARALLEL.labels("two_conn").inc()
        async with pool.acquire() as conn_bm, pool.acquire() as conn_vec:
            bm_res, vec_res = await asyncio.gather(
                _bm25_search(conn_bm, query, settings.top_k_bm25, user, filters),
                _vector_search(conn_vec, vec_literal, settings.top_k_vector, user, filters),
                return_exceptions=True,
            )
    else:
        SEARCH_PARALLEL.labels("one_conn").inc()
        async with pool.acquire() as conn:
            bm_res = await _safe(_bm25_search(conn, query, settings.top_k_bm25, user, filters))
            vec_res = await _safe(
                _vector_search(conn, vec_literal, settings.top_k_vector, user, filters)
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

    SEARCH_LATENCY.observe(time.perf_counter() - _t0)

    # ---- 写缓存（doc_id 序列化为字符串，读回来要能用）----
    if cache_key:
        await _cache_set(cache_key, candidates, settings.search_cache_ttl)

    return candidates


async def _safe(coro):
    """单连接串行模式下不让单路异常拖垮另一路。"""
    try:
        return await coro
    except Exception as exc:  # noqa: BLE001
        return exc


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
