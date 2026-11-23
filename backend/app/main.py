"""FastAPI 应用入口。"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from arq import create_pool as create_arq_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from .api import auth, audit, chat, documents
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
        await app.state.arq.aclose()
        await pool.close()


app = FastAPI(
    title=settings.app_name,
    version="0.1.0",
    description="企业知识库 RAG：BM25 关键词 + 向量语义混合检索，支持上百份文档批量入库与多用户并发问答。",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    # 白名单来自 CORS_ORIGINS（逗号分隔）；dev 未配置时为 ['*']
    allow_origins=settings.cors_origin_list,
    allow_credentials=False,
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
    try:
        response = await call_next(request)
    except Exception:
        # 交给 exception_handler 处理，但先回写 request_id
        raise
    response.headers[REQUEST_ID_HEADER] = rid
    return response


app.include_router(auth.router)
app.include_router(documents.router)
app.include_router(chat.router)
app.include_router(audit.router)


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
    pool = request.app.state.pool
    db_ok = await pool.fetchval("SELECT 1") == 1
    return {"status": "ok", "db": db_ok, "search_backend": search_backend(), "score_fn": score_fn()}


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
