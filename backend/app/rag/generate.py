"""提示词组装 + 流式生成（OpenAI 兼容接口）。"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator, Callable

import httpx

from ..config import settings

log = logging.getLogger(__name__)

# LLM 专用长连接客户端：进程内单例，在 lifespan/shutdown 里关闭。
# 不每次新建的原因：每次问答都要重做 TCP+TLS 握手（上游往往异地），
# 并发高时还会堆积 TIME_WAIT 端口。
_client: httpx.AsyncClient | None = None


def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.llm_timeout, connect=15.0),
            limits=httpx.Limits(max_connections=max(4, settings.llm_concurrency), max_keepalive_connections=8),
        )
    return _client


async def aclose() -> None:
    global _client
    if _client is not None:
        try:
            await _client.aclose()
        except Exception:  # noqa: BLE001
            log.debug("关闭 LLM 客户端失败", exc_info=True)
        _client = None


SYSTEM_PROMPT = """你是「企业知识库」的问答助手。请严格遵守：
1. 只依据【参考资料】作答，不要编造资料中没有的信息。
2. 引用资料时在句末标注编号，例如 [1]、[2]。
3. 如果资料不足以回答问题，直接说明「知识库中未找到相关内容」，并指出缺少什么信息。
4. 用简体中文回答，条理清晰；涉及步骤、参数、条款时保持原文表述，不要改写数字和专有名词。
5. 不要提及「参考资料」这四个字之外的任何元信息（如检索、向量、切片）。"""

_NO_CONTEXT_ANSWER = "知识库中未找到与该问题相关的内容。请换个说法再试，或先把相关文档上传到知识库。"

_llm_semaphore: asyncio.Semaphore | None = None


def llm_semaphore() -> asyncio.Semaphore:
    global _llm_semaphore
    if _llm_semaphore is None:
        _llm_semaphore = asyncio.Semaphore(max(1, settings.llm_concurrency))
    return _llm_semaphore


def build_context(rows: list[dict]) -> str:
    blocks = []
    for i, row in enumerate(rows, start=1):
        header = f"【资料{i}】《{row.get('filename', '未知文件')}》"
        if row.get("heading"):
            header += f" · {row['heading']}"
        if row.get("page_from"):
            header += f" · 第{row['page_from']}页"
        blocks.append(f"{header}\n{row['content']}")
    return "\n\n---\n\n".join(blocks)


def build_messages(question: str, rows: list[dict], history: list[dict] | None = None) -> list[dict]:
    context = build_context(rows)
    messages: list[dict] = [{"role": "system", "content": SYSTEM_PROMPT}]

    # 最近几轮对话用于理解指代，限制条数避免浪费上下文
    for item in (history or [])[-6:]:
        if item.get("role") in ("user", "assistant") and item.get("content"):
            messages.append({"role": item["role"], "content": item["content"][:1500]})

    messages.append(
        {
            "role": "user",
            "content": f"【参考资料】\n{context}\n\n【问题】\n{question}",
        }
    )
    return messages


async def stream_answer(
    messages: list[dict],
    on_usage: Callable[[dict], None] | None = None,
) -> AsyncIterator[str]:
    """流式产出回答文本片段。

    on_usage: 可选回调，收到 OpenAI 兼容接口的 usage 字段（需 stream_options.include_usage）。
    上游不返回 usage 时不会调用（此时只统计字数，不估算 token）。

    复用进程内单例 httpx.AsyncClient：每次问答新建客户端意味着每次都要
    重做 TCP + TLS 握手（上游 LLM 往往在境外/跨云），并发高时还会耗尽本地端口。
    """
    if not settings.llm_base_url or not settings.llm_api_key:
        raise RuntimeError("未配置 LLM_BASE_URL / LLM_API_KEY")

    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": settings.llm_temperature,
        "max_tokens": settings.llm_max_tokens,
        "stream": True,
        # 让 OpenAI 兼容接口在最后一个 chunk 返回 usage（DeepSeek/硅基流动均支持）
        "stream_options": {"include_usage": True},
    }
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    headers = {
        "Authorization": f"Bearer {settings.llm_api_key}",
        "Content-Type": "application/json",
    }

    async with llm_semaphore():
        client = _get_client()
        async with client.stream("POST", url, json=payload, headers=headers) as resp:
            if resp.status_code >= 400:
                body = (await resp.aread()).decode("utf-8", "ignore")[:500]
                raise RuntimeError(f"LLM 接口返回 {resp.status_code}：{body}")

            async for raw in resp.aiter_lines():
                if not raw or not raw.startswith("data:"):
                    continue
                data = raw[5:].strip()
                if data == "[DONE]":
                    break
                try:
                    chunk = json.loads(data)
                except json.JSONDecodeError:
                    continue
                choices = chunk.get("choices") or []
                usage = chunk.get("usage")
                if usage and on_usage is not None:
                    try:
                        on_usage(usage)
                    except Exception:  # noqa: BLE001
                        log.warning("usage 回调失败，忽略", exc_info=True)
                if not choices:
                    continue
                delta = choices[0].get("delta") or {}
                piece = delta.get("content")
                if piece:
                    yield piece


async def complete_answer(messages: list[dict]) -> str:
    """非流式（用于内部/测试）。"""
    parts: list[str] = []
    async for piece in stream_answer(messages):
        parts.append(piece)
    return "".join(parts)


def no_context_answer() -> str:
    return _NO_CONTEXT_ANSWER


_REWRITE_PROMPT = """把用户最新的问题改写成一句可以独立检索的完整问题。
规则：
1. 如果最新问题已经包含完整主语和意图，原样返回。
2. 如果有「它 / 这个 / 上面 / 那个 / 继续」等指代，根据对话历史补全主语。
3. 只输出改写后的问题本身，不要任何解释、引号或前缀。
4. 不要回答这个问题，只做改写。"""


async def rewrite_query(question: str, history: list[dict]) -> str:
    """多轮对话查询改写：把「它支持什么」补全成「XX 系统支持什么」。

    为什么需要：混合检索是对字面意义的匹配，一句「那它呢」检索不出任何东西，
    用户会觉得“多轮对话根本用不了”。改写后再检索，命中率差异非常大。

    失败一律降级为原问题（多一次 LLM 调用不能成为新的故障点）：
    未配置、超时、返回空、返回得太离谱（超长/含换行）都直接用原问题。
    """
    q = (question or "").strip()
    if not settings.query_rewrite_enabled or not history or not q:
        return q
    if len(q) > settings.query_rewrite_max_chars:
        return q  # 已经够完整了，省一次调用
    if not settings.llm_base_url or not settings.llm_api_key:
        return q

    msgs = [{"role": "system", "content": _REWRITE_PROMPT}]
    for turn in history[-4:]:
        msgs.append({"role": turn["role"], "content": (turn["content"] or "")[:500]})
    msgs.append({"role": "user", "content": q})

    try:
        text = await asyncio.wait_for(_complete_once(msgs, max_tokens=128), timeout=8.0)
    except Exception:  # noqa: BLE001
        log.debug("查询改写失败，用原问题", exc_info=True)
        return q

    out = (text or "").strip().strip('"“”').replace("\n", " ").strip()
    if not out or len(out) > 200 or out == q:
        return q
    log.info("查询改写：%r -> %r", q, out)
    return out


async def _complete_once(messages: list[dict], max_tokens: int = 128) -> str:
    """非流式单次调用（改写、分类等内部用途），复用同一个连接池。"""
    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    payload = {
        "model": settings.llm_model,
        "messages": messages,
        "temperature": 0.0,
        "max_tokens": max_tokens,
        "stream": False,
    }
    resp = await _get_client().post(
        url,
        json=payload,
        headers={
            "Authorization": f"Bearer {settings.llm_api_key}",
            "Content-Type": "application/json",
        },
    )
    resp.raise_for_status()
    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        return ""
    return ((choices[0].get("message") or {}).get("content") or "").strip()
