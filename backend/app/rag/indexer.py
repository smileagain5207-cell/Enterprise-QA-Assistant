"""入库流水线：解析 → 切分 → 向量化 → 落库。由 worker 异步执行。"""

from __future__ import annotations

import asyncio
import logging
import uuid

from ..config import settings
from ..db import get_pool
from .chunker import chunk_text
from .embedder import get_embedder
from .parser import parse_file
from .search import segment

log = logging.getLogger(__name__)

_INSERT_SQL = """
INSERT INTO chunks (doc_id, seq, heading, content, content_seg, page_from, page_to, embedding)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8::vector)
"""


async def _set_progress(
    doc_id: uuid.UUID,
    *,
    status: str | None = None,
    stage: str | None = None,
    progress: int | None = None,
    error: str | None = None,
    **extra,
) -> None:
    fields = ["updated_at = now()"]
    values: list = []
    idx = 1

    def add(sql: str, value) -> None:
        nonlocal idx
        fields.append(f"{sql} = ${idx}")
        values.append(value)
        idx += 1

    if status is not None:
        add("status", status)
    if stage is not None:
        add("stage", stage)
    if progress is not None:
        add("progress", max(0, min(100, progress)))
    if error is not None:
        add("error", error)
    for key, value in extra.items():
        add(key, value)

    values.append(doc_id)
    await get_pool().execute(
        f"UPDATE documents SET {', '.join(fields)} WHERE id = ${idx}", *values
    )


async def index_document(doc_id: uuid.UUID) -> None:
    pool = get_pool()
    doc = await pool.fetchrow("SELECT * FROM documents WHERE id = $1", doc_id)
    if doc is None:
        log.warning("文档不存在，跳过：%s", doc_id)
        return

    try:
        # ---------- 1. 解析 ----------
        await _set_progress(doc_id, status="parsing", stage="解析文档", progress=3, error=None)
        parsed = await parse_file(doc["stored_path"])
        text = parsed["text"]
        await _set_progress(doc_id, page_count=parsed["page_count"], char_count=len(text), parser=parsed["parser"])

        # ---------- 2. 切分 ----------
        await _set_progress(doc_id, status="chunking", stage="结构化切分", progress=12)
        chunks = await asyncio.to_thread(
            chunk_text,
            text,
            settings.chunk_size,
            settings.chunk_overlap,
            parsed["page_count"],
            parsed.get("pages") or [],
        )
        if not chunks:
            raise RuntimeError("切分结果为空（文档内容可能过短）")
        total = len(chunks)
        log.info("文档 %s 切分为 %d 片", doc["filename"], total)

        # ---------- 3. 向量化 ----------
        await _set_progress(
            doc_id, status="embedding", stage=f"向量化 0/{total}", progress=15, chunk_count=total
        )
        embedder = get_embedder()
        batch_size = max(1, settings.embedding_batch_size)
        vectors: list[list[float]] = []
        for start in range(0, total, batch_size):
            batch = chunks[start : start + batch_size]
            vectors.extend(await embedder.embed([c["content"] for c in batch]))
            done = min(start + batch_size, total)
            await _set_progress(
                doc_id,
                stage=f"向量化 {done}/{total}",
                progress=15 + int(70 * done / total),
            )

        # ---------- 4. 落库 ----------
        await _set_progress(doc_id, stage="写入索引", progress=88)
        segs = await asyncio.to_thread(lambda: [segment(c["content"]) for c in chunks])
        records = [
            (
                doc_id,
                chunks[i]["seq"],
                chunks[i]["heading"],
                chunks[i]["content"],
                segs[i],
                chunks[i]["page_from"],
                chunks[i]["page_to"],
                "[" + ",".join(f"{x:.6f}" for x in vectors[i]) + "]",
            )
            for i in range(total)
        ]

        async with pool.acquire() as conn, conn.transaction():
            await conn.execute("DELETE FROM chunks WHERE doc_id = $1", doc_id)
            await conn.executemany(_INSERT_SQL, records)
            await conn.execute(
                "UPDATE documents SET status='ready', stage='完成', progress=100, error=NULL, "
                "chunk_count=$2, updated_at=now() WHERE id=$1",
                doc_id,
                total,
            )
        log.info("文档入库完成：%s（%d 片）", doc["filename"], total)

    except Exception as exc:  # noqa: BLE001
        # 完整异常（可能含上游 API 返回体、URL、内网地址）只进日志；
        # 落库的 error 只保留异常类型，供上传者/管理员排查时对日志
        kind = exc.__class__.__name__
        message = str(exc) or kind
        log.exception("文档处理失败 %s：%s", doc["filename"], message)
        await _set_progress(
            doc_id,
            status="failed",
            stage="失败",
            progress=0,
            error=f"处理失败（{kind}），请查看服务日志或联系管理员",
            attempts=int(doc["attempts"]) + 1,
        )
