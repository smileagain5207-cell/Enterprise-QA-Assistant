"""数据库连接池、schema 初始化、检索后端探测。"""

from __future__ import annotations

import logging
from pathlib import Path

import asyncpg

from .config import settings

log = logging.getLogger(__name__)

_pool: asyncpg.Pool | None = None
_search_backend: str = "tsvector"      # tsvector | pg_search
_score_fn: str = ""                     # paradedb.score / pdb.score


async def _init_connection(conn: asyncpg.Connection) -> None:
    await conn.execute("SET statement_timeout = '180s'")
    await conn.execute(f"SET hnsw.ef_search = {settings.hnsw_ef_search}")


async def create_pool() -> asyncpg.Pool:
    return await asyncpg.create_pool(
        dsn=settings.database_url,
        min_size=2,
        max_size=20,
        max_inactive_connection_lifetime=300,
        command_timeout=180,
        init=_init_connection,
    )


def set_pool(pool: asyncpg.Pool) -> None:
    global _pool
    _pool = pool


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError("数据库连接池尚未初始化")
    return _pool


# --------------------------------------------------------------------------- #
# 检索后端
# --------------------------------------------------------------------------- #
def search_backend() -> str:
    return _search_backend


def score_fn() -> str:
    return _score_fn


async def _detect_score_fn(conn: asyncpg.Connection) -> str:
    """找到 pg_search 提供的 score 函数（不同版本叫 paradedb.score 或 pdb.score）。"""
    rows = await conn.fetch(
        """
        SELECT n.nspname AS ns, p.proname AS name, pg_get_function_identity_arguments(p.oid) AS args
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
        WHERE p.proname = 'score'
        """
    )
    for r in rows:
        if r["ns"] in ("paradedb", "pdb") and "bigint" in (r["args"] or ""):
            return f"{r['ns']}.{r['name']}"
    for r in rows:
        if r["ns"] in ("paradedb", "pdb"):
            return f"{r['ns']}.{r['name']}"
    return ""


async def _ensure_bm25_index(conn: asyncpg.Connection) -> bool:
    """尝试建立 Tantivy BM25 索引（含 jieba 中文分词）。失败则回退 tsvector。"""
    candidates = [
        # pg_search >= 0.16 的新语法
        "CREATE INDEX IF NOT EXISTS chunks_bm25_idx ON chunks "
        "USING paradedb (id, (content::pdb.jieba))",
        # 旧语法
        "CREATE INDEX IF NOT EXISTS chunks_bm25_idx ON chunks "
        "USING bm25 (id, (content::pdb.jieba)) WITH (key_field = 'id')",
        # 更旧的语法，依赖默认分词器
        "CREATE INDEX IF NOT EXISTS chunks_bm25_idx ON chunks "
        "USING bm25 (id, content) WITH (key_field = 'id')",
    ]
    for sql in candidates:
        try:
            await conn.execute(sql)
            log.info("BM25 索引就绪：%s", sql.split("USING")[1].split("(")[0].strip())
            return True
        except Exception as exc:  # noqa: BLE001
            log.warning("BM25 索引创建失败（%s）：%s", sql.split("USING")[1][:40].strip(), str(exc).splitlines()[0])
    return False


async def ensure_schema(pool: asyncpg.Pool) -> None:
    global _search_backend, _score_fn

    schema_sql = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    schema_sql = schema_sql.format(embedding_dim=settings.embedding_dim)

    async with pool.acquire() as conn:
        # pg_search 是可选扩展（ParadeDB 镜像自带）
        try:
            await conn.execute("CREATE EXTENSION IF NOT EXISTS pg_search")
        except Exception as exc:  # noqa: BLE001
            log.warning("pg_search 扩展不可用，BM25 将回退到 tsvector：%s", str(exc).splitlines()[0])

        await conn.execute(schema_sql)

        # 向量维度一致性校验
        actual = await conn.fetchval(
            """
            SELECT format_type(atttypid, atttypmod) FROM pg_attribute
            WHERE attrelid = 'chunks'::regclass AND attname = 'embedding' AND NOT attisdropped
            """
        )
        expected = f"vector({settings.embedding_dim})"
        if actual and actual != expected:
            count = await conn.fetchval("SELECT count(*) FROM chunks")
            if count == 0:
                log.warning("向量维度从 %s 调整为 %s（表为空，直接变更）", actual, expected)
                await conn.execute(f"ALTER TABLE chunks ALTER COLUMN embedding TYPE {expected}")
            else:
                raise RuntimeError(
                    f"向量维度不匹配：数据库为 {actual}，配置为 {expected}，且已有 {count} 条切片。"
                    "请清空 chunks 后重建索引，或把 EMBEDDING_DIM 改回原值。"
                )

        has_pg_search = await conn.fetchval(
            "SELECT count(*) FROM pg_extension WHERE extname = 'pg_search'"
        )
        if has_pg_search:
            ok = await _ensure_bm25_index(conn)
            fn = await _detect_score_fn(conn) if ok else ""
            if ok and fn:
                _search_backend, _score_fn = "pg_search", fn
                log.info("检索后端：pg_search(BM25, tantivy) score=%s", fn)
                return
            log.warning("pg_search 存在但索引/评分函数不可用，回退 tsvector")

    _search_backend, _score_fn = "tsvector", ""
    log.warning("检索后端：tsvector + jieba（BM25 近似，ts_rank_cd）")
