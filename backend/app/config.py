"""全局配置（全部来自环境变量 / .env）。"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore", case_sensitive=False)

    # ---- 基础 ----
    app_name: str = "企业知识库 RAG"
    app_env: Literal["dev", "prod"] = "dev"
    secret_key: str = "change-me-please-use-a-long-random-string"
    access_token_expire_minutes: int = 60 * 24 * 7
    allow_register: bool = False

    # CORS：逗号分隔的允许来源白名单；dev 下留空则允许全部
    cors_origins: str = ""

    # ---- 登录凭证方式 ----
    # true：token 走 httpOnly Cookie（推荐，XSS 偷不到）；false：前端放 localStorage
    # 两种方式后端都支持（Authorization 头优先，其次 Cookie），便于脚本/CI 继续用 Bearer。
    auth_cookie_enabled: bool = True
    auth_cookie_name: str = "kb_session"
    # 生产上 HTTPS 必须置 true，否则浏览器不会回传 Cookie（本地 http 调试置 false）
    auth_cookie_secure: bool = False
    # API 文档（/docs、/openapi.json）：默认跟随 app_env，proding 关闭
    enable_api_docs: bool = False

    # ---- 登录限流 / 密码策略 ----
    login_max_attempts: int = 5          # 窗口内最多失败次数
    login_window_seconds: int = 300      # 窗口长度（秒）
    password_min_length: int = 8

    admin_email: str = "admin@example.com"
    admin_password: str = "admin12345"

    # ---- 存储 ----
    database_url: str = "postgresql://rag:rag@localhost:5432/rag"
    redis_url: str = "redis://localhost:6379/0"
    data_dir: str = "./data"
    upload_dir: str = ""
    max_upload_mb: int = 50
    max_files_per_request: int = 20

    # ---- 存储后端（local | s3）----
    storage_backend: Literal["local", "s3"] = "local"
    s3_endpoint: str = ""
    s3_bucket: str = "kb-docs"
    s3_access_key: str = ""
    s3_secret_key: str = ""
    s3_region: str = "us-east-1"

    # ---- 配额 ----
    # 单个用户可用存储上限（MB）；0 = 不限。超限上传直接 413，避免少数人塔掉整个库。
    user_storage_quota_mb: int = 0
    # 回收站保留天数，0 = 永久保留（自动清理需要定时任务，此处只记录值供运维参考）
    trash_retention_days: int = 30

    # ---- 向量 ----
    embedding_provider: Literal["openai", "local"] = "openai"
    embedding_base_url: str = ""
    embedding_api_key: str = ""
    embedding_model: str = "BAAI/bge-m3"
    embedding_dim: int = 1024
    embedding_batch_size: int = 32
    embedding_concurrency: int = 4
    local_embedding_model: str = "BAAI/bge-m3"
    hf_endpoint: str = ""

    # ---- 生成 ----
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_temperature: float = 0.2
    llm_max_tokens: int = 2048
    llm_timeout: float = 120.0
    llm_concurrency: int = 10
    # 部分中转网关要求带会话头（opencode 的 x-opencode-session）；留空则进程内自动生成
    llm_session_id: str = ""

    # ---- LLM 计费（元 / 千 token，用于成本核算；填 0 则不估算金额）----
    llm_price_prompt_per_1k: float = 0.0
    llm_price_completion_per_1k: float = 0.0
    llm_price_currency: str = "CNY"

    # ---- Agent 计划（DAG）----
    agent_dag_enabled: bool = True
    agent_max_steps: int = 4          # 单次计划最多几步
    agent_step_retry: int = 1         # 单步失败重试次数（含首次）
    agent_token_budget: int = 6000    # 计划预估超过它 → 降级为单步检索
    agent_cache_ttl: int = 300        # 步骤结果缓存（同参数不重复执行）

    # ---- 检索 ----
    chunk_size: int = 700
    chunk_overlap: int = 120
    top_k_bm25: int = 50
    top_k_vector: int = 50
    top_k_final: int = 6
    rrf_k: int = 60
    hnsw_ef_search: int = 100

    rerank_base_url: str = ""
    rerank_api_key: str = ""
    rerank_model: str = ""
    rerank_top_n: int = 30

    # ---- 表格结构化 ----
    # 图片/扫描件通道用视觉模型抽表；留空则视为未启用（不调、不花钱）
    vision_base_url: str = ""
    vision_api_key: str = ""
    vision_model: str = "Qwen/Qwen2.5-VL-72B-Instruct"
    vision_timeout: float = 180.0
    # 表头歧义交给模型裁决（只对没匹配上的列调用，省钱）
    table_llm_arbitration: bool = True
    # 模板映射缓存目录（同一模板复用上次结果，不重复调模型）
    table_cache_dir: str = "./data/table_templates"

    # ---- 检索缓存 / 并发 / 流式 ----
    # 检索结果缓存 TTL（秒）；0 = 关闭缓存。文档增删会自动 bump 版本号使缓存失效。
    search_cache_ttl: int = 300
    # 检索是否让 BM25 与向量两路并行（各占一个连接）。连接池紧张时可关掉改串行复用单连接。
    search_parallel: bool = True
    # SSE 心跳间隔（秒）。LLM 首 token 可能很慢，中间代理通常 60s 无数据就断流。
    sse_heartbeat_seconds: float = 15.0

    # ---- 多轮对话查询改写 ----
    # 开启后，带历史的多轮问答会先用一次非流式小请求把「它/这个/上面说的」
    # 改写成可以单独检索的完整问题，否则模糊指代会检索不到任何东西。
    query_rewrite_enabled: bool = True
    query_rewrite_max_chars: int = 40  # 超短的问题（如“继续”）才值得改写

    # ---- 后台入库重试 ----
    # 可重试错误（上游超时/限流/DB 抖动）最多尝试次数，超过则标 failed。
    index_max_attempts: int = 3

    # ---- 计算执行（模型生成的表达式 / 代码）----
    # 关了不影响问答；开着但环境里没有 Docker 时，API 返回 503 并提示原因。
    compute_enabled: bool = True
    compute_sandbox_image: str = "python:3.12-slim"
    # 装了 gVisor 后可填 runsc，容器加固参数一行不改；未装则留空走默认 runc
    compute_sandbox_runtime: str = ""
    compute_memory_mb: int = 256
    compute_nano_cpus: int = 500_000_000          # 0.5 core
    compute_pids_limit: int = 64
    compute_default_timeout_ms: int = 5_000
    compute_max_timeout_ms: int = 30_000
    compute_max_code_bytes: int = 32 * 1024
    compute_max_stdout_bytes: int = 64 * 1024
    compute_max_stderr_bytes: int = 2 * 1024
    # 每用户每窗口的调用次数（内存实现，与登录限流同一套滑动窗口）
    compute_rate_limit: int = 20
    compute_rate_window_seconds: int = 60
    # 进程内并发上限（容器很重，不跟着 LLM 并发数走）
    compute_max_concurrency: int = 2

    @property
    def uploads_path(self) -> str:
        import os

        base = self.upload_dir or os.path.join(self.data_dir, "uploads")
        os.makedirs(base, exist_ok=True)
        return base

    @property
    def cors_origin_list(self) -> list[str]:
        """解析 CORS_ORIGINS（逗号分隔）。dev 未配置时返回 ['*']；其他环境未配置则拒绝全部跨域。"""
        items = [x.strip().rstrip("/") for x in (self.cors_origins or "").split(",") if x.strip()]
        if items:
            return items
        return ["*"] if self.app_env == "dev" else []

    @property
    def rerank_enabled(self) -> bool:
        return bool(self.rerank_base_url and self.rerank_api_key and self.rerank_model)


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
