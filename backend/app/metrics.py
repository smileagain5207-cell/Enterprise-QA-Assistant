"""Prometheus 指标。

只暴露低基数（low-cardinality）标签，避免 path 里带 uuid 把时间序列打爆：
  * HTTP：method / route(模板) / status
  * 业务：检索、LLM token、embedding 调用、按状态统计的文档数（Gauge 每次抓取时刷新）
"""

from __future__ import annotations

from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, Histogram, generate_latest
from starlette.responses import Response

HTTP_REQUESTS = Counter(
    "kb_http_requests_total", "HTTP 请求数", ["method", "route", "status"]
)
HTTP_LATENCY = Histogram(
    "kb_http_request_duration_seconds", "HTTP 请求耗时（秒）", ["method", "route"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60),
)
SEARCH_TOTAL = Counter(
    "kb_search_total", "混合检索次数", ["result"]  # hit | empty | error
)
SEARCH_LATENCY = Histogram(
    "kb_search_duration_seconds", "检索耗时（秒）", buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5)
)
SEARCH_CACHE = Counter(
    "kb_search_cache_total", "检索缓存命中情况", ["result"]  # hit | miss | skip
)
SEARCH_PARALLEL = Counter(
    "kb_search_conn_mode_total", "检索占用连接数模式", ["mode"]  # two_conn | one_conn
)
LLM_TOKENS = Counter(
    "kb_llm_tokens_total", "LLM token 用量", ["kind"]  # prompt | completion
)
LLM_REQUESTS = Counter(
    "kb_llm_requests_total", "LLM 调用次数", ["result"]  # ok | error
)
EMBEDDING_CALLS = Counter(
    "kb_embedding_calls_total", "Embedding 调用次数", ["result"]  # ok | error
)
DOCS_BY_STATUS = Gauge(
    "kb_documents_by_status", "按状态统计的可见文档数", ["status"]
)
AUDIT_EVENTS = Counter(
    "kb_audit_events_total", "审计事件数", ["action", "ok"]
)
COMPUTE_RUNS = Counter(
    "kb_compute_runs_total", "代码/表达式执行次数", ["path", "result"]
)  # path: expr|sandbox; result: ok|rejected|blocked|timeout|oom|error
COMPUTE_LATENCY = Histogram(
    "kb_compute_duration_seconds", "计算执行耗时（秒）", ["path"],
    buckets=(0.001, 0.005, 0.05, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)

# ---- 表格结构化（运价文件）----
RATE_TABLES = Counter(
    "kb_rate_tables_total", "运价表解析结果", ["source", "status"]
)  # source: xlsx|xls|pdf|image; status: parsed|needs_review
RATE_RECORDS = Counter("kb_rate_records_total", "运价条目数", ["source"])
RATE_ISSUES = Counter("kb_rate_issues_total", "运价校验问题数", ["level"])  # error|warn


def _route_label(request) -> str:
    """优先用路由模板（/api/documents/{doc_id}），避免高基数。"""
    route = request.scope.get("route")
    path = getattr(route, "path", None)
    if path:
        return path
    return request.url.path


def render() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
