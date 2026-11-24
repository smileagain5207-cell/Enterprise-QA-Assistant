"""ARQ 异步任务 worker：处理文档解析与向量化。

单独进程运行：python -m app.worker
"""

from __future__ import annotations

import logging
import uuid

from arq import run_worker
from arq.connections import RedisSettings

from .config import settings
from .db import create_pool, ensure_schema, set_pool
from .rag.embedder import warmup
from .rag.indexer import index_document

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger(__name__)


async def process_document(ctx: dict, doc_id: str) -> str:
    # arq 把当前尝试次数放在 ctx['job_try']（从 1 开始）
    await index_document(uuid.UUID(doc_id), attempt=int(ctx.get("job_try") or 1))
    return doc_id


async def startup(ctx: dict) -> None:
    pool = await create_pool()
    set_pool(pool)
    await ensure_schema(pool)
    await warmup()
    log.info("worker 启动完成，redis=%s", settings.redis_url)


async def shutdown(ctx: dict) -> None:
    from .cache import close as close_cache
    from .db import get_pool
    from .rag.embedder import aclose as close_embedder
    from .rag.generate import aclose as close_llm
    from .rag.search import aclose as close_search

    for closer in (close_llm, close_search, close_embedder, close_cache):
        try:
            await closer()
        except Exception:  # noqa: BLE001
            pass
    try:
        await get_pool().close()
    except Exception:  # noqa: BLE001
        pass
    log.info("worker 已关闭")


class WorkerSettings:
    functions = [process_document]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_jobs = 2                 # 同时处理的文档数，避免打爆 embedding 配额
    job_timeout = 3600
    keep_result = 3600
    # 重试次数由上层的 config.index_max_attempts 控制（indexer 里分类后 decide），
    # 这里的 max_tries 只作为兜底，防止意外异常无限重试。
    max_tries = 5


if __name__ == "__main__":
    run_worker(WorkerSettings)
