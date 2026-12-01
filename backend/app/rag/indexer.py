"""入库流水线：解析 → 切分 → 向量化 → 落库。由 worker 异步执行。"""

from __future__ import annotations

import asyncio
import logging
import uuid
from pathlib import Path

import httpx

from ..config import settings
from ..db import get_pool
from ..storage import resolve_path
from .chunker import chunk_text
from .embedder import EmbeddingError, get_embedder
from .parser import ParseError, parse_file
from .search import invalidate_cache, segment

log = logging.getLogger(__name__)

# 重试策略：区分「值得重试」与「重试也没用」。
# 值得重试：上游 embedding 超时/限流/连接失败、数据库连接抖动（几分钟后可能自好）。
# 不值得重试：文件格式不支持、文件损坏、维度配置错——重试只是再一次浪费配额。
_RETRYABLE = (
    httpx.TimeoutException,
    httpx.TransportError,
    EmbeddingError,
    asyncio.TimeoutError,
    ConnectionError,
    OSError,
)


RATE_SUFFIXES = {".xlsx", ".xlsm", ".xls", ".pdf", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}


class EmptyContentError(RuntimeError):
    """文件读得出来，但里面没有可用的东西（空白图/纯图片无文字）。

    单独一类是为了给用户看一句人话，而不是「处理失败（RuntimeError）」。
    """


async def _index_rate_tables(pool, doc, chunks: list[dict]) -> list[tuple[str, str]]:
    """表格类文件额外跑一道结构化；返回 [(切片标题, 内容)]。

    为什么失败不影响主流程：结构化解析依赖版式推断，遇到没见过的模板
    应该退化成「普通文档检索」而不是让整份文件失败。
    """
    suffix = Path(doc["filename"]).suffix.lower()
    if suffix not in RATE_SUFFIXES:
        return []

    from ..tables.service import parse_rate_file_async
    from ..tables.store import save_rate_result

    try:
        result = await parse_rate_file_async(resolve_path(doc["stored_path"]))
    except Exception as exc:  # noqa: BLE001
        log.warning("表格结构化失败，降级为纯文本检索 %s：%s", doc["filename"], exc)
        return []

    if not result.tables and not result.texts:
        return []

    if result.tables:
        try:
            await save_rate_result(pool, doc["id"], result)
        except Exception:  # noqa: BLE001
            log.warning("结构化结果落库失败 %s", doc["filename"], exc_info=True)

    m = result.metrics()
    try:
        from ..metrics import RATE_ISSUES, RATE_RECORDS, RATE_TABLES

        for table in result.tables:
            status = "needs_review" if any(i.level == "error" for i in table.issues) else "parsed"
            RATE_TABLES.labels(result.source, status).inc()
            RATE_RECORDS.labels(result.source).inc(len(table.records))
            for issue in table.issues:
                RATE_ISSUES.labels(issue.level).inc()
    except Exception:  # noqa: BLE001
        log.debug("结构化指标上报失败（不影响主流程）", exc_info=True)

    log.info(
        "表格结构化 %s：%d 张表 / %d 条 / error %d / needs_review=%s / ocr_only=%s",
        doc["filename"], m["tables"], m["records"], m["errors"], m["needs_review"], m["ocr_only"],
    )
    heading = "图片文字（OCR）" if result.ocr_only else "结构化运价表"
    return [(heading, text) for text in result.texts]


def is_retryable(exc: BaseException) -> bool:
    if isinstance(exc, _RETRYABLE):
        return True
    # asyncpg 的连接类异常不一定继承内置 ConnectionError，用类名兜底
    name = exc.__class__.__name__.lower()
    module = exc.__class__.__module__ or ""
    if module.startswith("asyncpg") and any(k in name for k in ("connection", "interface", "too many", "timeout")):
        return True
    return False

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


async def index_document(doc_id: uuid.UUID, attempt: int = 1) -> None:
    pool = get_pool()
    doc = await pool.fetchrow("SELECT * FROM documents WHERE id = $1", doc_id)
    if doc is None:
        log.warning("文档不存在，跳过：%s", doc_id)
        return

    try:
        # ---------- 1. 解析 ----------
        await _set_progress(doc_id, status="parsing", stage="解析文档", progress=3, error=None)
        suffix = Path(doc["filename"]).suffix.lower()
        try:
            parsed = await parse_file(resolve_path(doc["stored_path"]))
        except ParseError as exc:
            # 扫描件 PDF / 图片没有文本层：只要它属于表格类文件，就交给结构化通道，
            # 不要把整份文件判为失败（结构化结果本身就是可检索的文本）
            if suffix not in RATE_SUFFIXES:
                raise
            log.warning("无文本层，改走结构化通道 %s：%s", doc["filename"], exc)
            parsed = {"text": "", "page_count": 0, "pages": [], "parser": "structured"}
        text = parsed["text"]
        await _set_progress(doc_id, page_count=parsed["page_count"], char_count=len(text), parser=parsed["parser"])

        # ---------- 2. 切分 ----------
        await _set_progress(doc_id, status="chunking", stage="结构化切分", progress=12)
        chunks = (
            await asyncio.to_thread(
                chunk_text,
                text,
                settings.chunk_size,
                settings.chunk_overlap,
                parsed["page_count"],
                parsed.get("pages") or [],
            )
            if text.strip()
            else []
        )

        # ---------- 2.5 表格结构化（仅表格类文件；失败不影响主流程）----------
        rate_texts = await _index_rate_tables(pool, doc, chunks)
        if rate_texts:
            base_seq = len(chunks)
            for i, (heading, content) in enumerate(rate_texts):
                chunks.append(
                    {
                        "seq": base_seq + i,
                        "heading": heading,
                        "content": content,
                        "page_from": None,
                        "page_to": None,
                    }
                )

        if not chunks and not rate_texts:
            raise EmptyContentError("未从该文件识别到可用内容（图片需包含表格或文字）")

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
        # 新内容入索引，旧检索缓存立即失效（否则用户会继续看到过期结果）
        await invalidate_cache()

    except Exception as exc:  # noqa: BLE001
        # 完整异常（可能含上游 API 返回体、URL、内网地址）只进日志；
        # 落库的 error 只保留异常类型，供上传者/管理员排查时对日志
        kind = exc.__class__.__name__
        message = str(exc) or kind
        log.exception("文档处理失败 %s：%s", doc["filename"], message)

        # 可重试异常：不写 failed，抛出交给 ARQ 重试（带退避），避免用户看到假失败
        if is_retryable(exc) and attempt < settings.index_max_attempts:
            from arq import Retry

            delay = min(30 * attempt, 300)  # 30s / 60s / ... 封顶 5 分钟
            log.warning(
                "文档 %s 因可重试错误（%s）排队重试（第 %d 次，%ds 后）",
                doc["filename"], kind, attempt + 1, delay,
            )
            await _set_progress(
                doc_id,
                status="queued",
                stage=f"等待重试（第 {attempt + 1} 次）",
                error=None,
                attempts=int(doc["attempts"]) + 1,
            )
            raise Retry(defer=delay) from exc

        await _set_progress(
            doc_id,
            status="failed",
            stage="失败" if not is_retryable(exc) else "重试次数已用尽",
            progress=0,
            error=(str(exc) if isinstance(exc, EmptyContentError)
                   else f"处理失败（{kind}），请查看服务日志或联系管理员"),
            attempts=int(doc["attempts"]) + 1,
        )
