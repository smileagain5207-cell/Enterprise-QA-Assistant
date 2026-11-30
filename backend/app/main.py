"""FastAPI 应用入口。"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from arq import create_pool as create_arq_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import metrics
from .api import audit, auth, chat, compute, documents, feedback, llm
from .config import settings
from .db import create_pool, ensure_schema, score_fn, search_backend, set_pool
from .errors import (
    REQUEST_ID_HEADER,
    new_request_id,
    public_message,
    request_id_of,
    set_request_id,
)
from .rag.embedder import warmup
from .security import hash_password
from .storage import ALLOWED_EXTENSIONS

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger(__name__)


async def _seed_admin(pool) -> None:
    count = await pool.fetchval("SELECT count(*) FROM users")
    if count:
        return
    await pool.execute(
        "INSERT INTO users (email, display_name, password_hash, role) VALUES ($1, $2, $3, 'admin')",
        settings.admin_email.strip().lower(),
        "管理员",
        hash_password(settings.admin_password),
    )
    log.warning("已创建初始管理员：%s（请登录后立刻修改密码）", settings.admin_email)


def _check_security_config() -> None:
    """启动安全校验：默认密钥/默认管理员密码在 prod 拒绝启动，dev 仅告警。"""
    secret_default = "change-me-please-use-a-long-random-string"
    admin_default = "admin12345"

    if settings.secret_key == secret_default or len(settings.secret_key) < 32:
        msg = (
            "SECRET_KEY 仍是默认值或长度不足 32 字符，JWT 可被任意伪造。"
            '请在 .env 设置随机 SECRET_KEY（生成：python -c "import secrets;print(secrets.token_urlsafe(48))"）'
        )
        if settings.app_env == "prod":
            raise RuntimeError(msg)
        log.warning(msg)

    if settings.admin_password == admin_default:
        msg = "ADMIN_PASSWORD 仍是默认值，首次启动会创建弱口令管理员。请在 .env 中修改。"
        if settings.app_env == "prod":
            raise RuntimeError(msg)
        log.warning(msg)


@asynccontextmanager
async def lifespan(app: FastAPI):
    pool = await create_pool()
    set_pool(pool)
    app.state.pool = pool

    await ensure_schema(pool)
    _check_security_config()
    try:
        from .migrate import run_migrations

        applied = await run_migrations(pool)
        if applied:
            log.info("已应用数据库迁移：%s", ", ".join(applied))
    except Exception as exc:  # noqa: BLE001
        log.error("数据库迁移失败（服务继续启动，请人工介入）：%s", str(exc).splitlines()[0])
        if settings.app_env == "prod":
            raise
    await _seed_admin(pool)

    app.state.arq = await create_arq_pool(RedisSettings.from_dsn(settings.redis_url))
    await warmup()

    log.info(
        "启动完成 | 检索后端=%s | 向量=%s(%s, %dd) | LLM=%s | 允许格式=%d 种",
        search_backend(),
        settings.embedding_provider,
        settings.embedding_model if settings.embedding_provider == "openai" else settings.local_embedding_model,
        settings.embedding_dim,
        settings.llm_model,
        len(ALLOWED_EXTENSIONS),
    )
    try:
        yield
    finally:
        # 逆序关闭：先释持外部连接（LLM/rerank/embedding/缓存），再关 DB 池
        from .cache import close as close_cache
        from .rag.embedder import aclose as close_embedder
        from .rag.generate import aclose as close_llm
        from .rag.search import aclose as close_search

        for closer in (close_llm, close_search, close_embedder, close_cache):
            try:
                await closer()
            except Exception:  # noqa: BLE001
                log.warning("关闭外部客户端失败", exc_info=True)
        await app.state.arq.aclose()
        await pool.close()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="企业知识库 RAG：BM25 关键词 + 向量语义混合检索，支持上百份文档批量入库与多用户并发问答。",
    lifespan=lifespan,
    # 生产默认关闭 /docs 与 /openapi.json：接口拓扑属于信息泄露面，
    # 需要时用 ENABLE_API_DOCS=true 单独打开（或加鉴权）。
    docs_url="/docs" if (settings.app_env != "prod" or settings.enable_api_docs) else None,
    redoc_url=None,
    openapi_url="/openapi.json" if (settings.app_env != "prod" or settings.enable_api_docs) else None,
)

app.add_middleware(
    CORSMiddleware,
    # 白名单来自 CORS_ORIGINS（逗号分隔）；dev 未配置时为 ['*']
    allow_origins=settings.cors_origin_list,
    # Cookie 方式需要 allow_credentials=True；但规范不允许 credentials + 通符 '*'
    # 共存（浏览器会直接拒绝），所以 dev 通符场景下降级为不带 credentials。
    allow_credentials=bool(settings.cors_origin_list and settings.cors_origin_list != ["*"]),
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=[REQUEST_ID_HEADER],
)


@app.middleware("http")
async def request_id_middleware(request: Request, call_next):
    """给每个请求分配 request_id：回写响应头，并注入日志上下文，便于用户报编号定位。"""
    rid = request.headers.get(REQUEST_ID_HEADER) or new_request_id()
    request.state.request_id = rid
    set_request_id(rid)
    import time

    started = time.perf_counter()
    response = await call_next(request)
    elapsed = time.perf_counter() - started
    response.headers[REQUEST_ID_HEADER] = rid

    # 指标：用路由模板做 label，避免 /api/documents/<uuid> 打爆时间序列
    if not request.url.path.startswith("/metrics"):
        route = metrics._route_label(request)
        metrics.HTTP_REQUESTS.labels(request.method, route, str(response.status_code)).inc()
        metrics.HTTP_LATENCY.labels(request.method, route).observe(elapsed)
    return response


app.include_router(auth.router)
app.include_router(documents.router)
app.include_router(chat.router)
app.include_router(audit.router)
app.include_router(llm.router)
app.include_router(feedback.router)
app.include_router(compute.router)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    # 完整堆栈只进日志；响应体里永不出现 str(exc)
    rid = request_id_of(request)
    log.exception("[%s] 未捕获异常 %s %s", rid, request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": public_message(exc), "request_id": rid},
        headers={REQUEST_ID_HEADER: rid},
    )


@app.get("/health")
async def health(request: Request) -> dict:
    """依赖矩阵：db / redis / arq / embedding / llm 逐个探。

    任何一项失败不影响接口本身返回（否则监控拿不到详情），但 status 会变成 degraded，
    并带 HTTP 503，便于负载均衡摘流。
    """
    pool = request.app.state.pool
    checks: dict[str, object] = {}

    # 1) 数据库
    try:
        checks["db"] = await pool.fetchval("SELECT 1") == 1
    except Exception:  # noqa: BLE001
        checks["db"] = False

    # 2) Redis / ARQ 队列
    try:
        arq = request.app.state.arq
        await arq.ping()
        checks["redis"] = True
    except Exception:  # noqa: BLE001
        checks["redis"] = False

    # 3) 向量化配置（是否就绪）
    try:
        from .rag.embedder import get_embedder

        get_embedder()
        checks["embedding"] = True
    except Exception:  # noqa: BLE001
        checks["embedding"] = False

    # 4) LLM 配置
    checks["llm"] = bool(settings.llm_base_url and settings.llm_api_key)

    # 5) 队列积压（能查则查，查不到不影响）
    try:
        queue_depth = await request.app.state.arq.zcard("arq:queue")
        checks["queue_depth"] = int(queue_depth or 0)
    except Exception:  # noqa: BLE001
        checks["queue_depth"] = None

    healthy = all(bool(checks[k]) for k in ("db", "redis", "embedding", "llm"))
    payload = {
        "status": "ok" if healthy else "degraded",
        **checks,
        "search_backend": search_backend(),
        "score_fn": score_fn(),
    }
    if not healthy:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.get("/metrics")
async def prometheus_metrics():
    """Prometheus 抓取端（无需鉴权，建议在网关层限制来源）。"""
    return metrics.render()


@app.get("/api/system/info")
async def system_info() -> dict:
    return {
        "app": settings.app_name,
        "env": settings.app_env,
        "search_backend": search_backend(),
        "score_fn": score_fn() or "ts_rank_cd",
        "embedding": {
            "provider": settings.embedding_provider,
            "model": settings.embedding_model
            if settings.embedding_provider == "openai"
            else settings.local_embedding_model,
            "dim": settings.embedding_dim,
        },
        "llm": {"model": settings.llm_model, "concurrency": settings.llm_concurrency},
        "retrieval": {
            "top_k_bm25": settings.top_k_bm25,
            "top_k_vector": settings.top_k_vector,
            "top_k_final": settings.top_k_final,
            "rrf_k": settings.rrf_k,
            "rerank": settings.rerank_enabled,
        },
        "chunk": {"size": settings.chunk_size, "overlap": settings.chunk_overlap},
        "upload": {
            "max_mb": settings.max_upload_mb,
            "max_files": settings.max_files_per_request,
            "extensions": sorted(ALLOWED_EXTENSIONS),
        },
    }
