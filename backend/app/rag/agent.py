"""带工具的问答循环（把检索到的资料 + 计算工具交给模型，由它决定要不要算）。

为什么需要这层，而不是让模型「自己算」：
    资料里的数字往往需要聚合（三份合同加起来、算 6% 税），模型直接口算会错，
    而且错得很自信。给它一个 `run_compute` 工具，让它把「怎么算」写成代码，
    由执行层把数算准——错了是代码错，能定位；不是「模型觉得大概是这样」。

为什么循环上限是 2 轮：
    一轮执行失败后模型还有一次改正机会（这是实测最有用的那种重试：参数写错、
    少了 round()）。再往上加只会拉长首字延迟，并把「模型反复调工具也没算对」
    这种本该暴露的问题掩盖掉。到达上限还在要求调工具 → 不再执行，直接结束。

失败语义：
    * 工具执行失败（超时/OOM/策略拒绝）不抛错，把错误文本回灌给模型，让它选择重试或说明；
    * 模型服务完全不支持 tools（有些兼容层直接 400）→ 降级为纯文本回答，并告诉前端
      「本次未能使用计算工具」，而不是让整条问答挂掉。
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable

from ..compute.tool import COMPUTE_TOOL, TOOL_NAME, adispatch, tool_result_message
from ..config import settings
from .generate import build_messages, stream_chat

log = logging.getLogger("app.agent")

MAX_TOOL_ROUNDS = 2


def _args_preview(arguments: str, limit: int = 120) -> str:
    """给前端看的参数摘要：一行、去换行、不暴露完整代码。"""
    flat = " ".join((arguments or "").split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _is_tools_unsupported(exc: RuntimeError) -> bool:
    """判断上游报错是不是「不支持 tools」。

    只认 400/422，且报错里要出现 tool/function 字样；
    401（密钥错）、429（限流）、5xx（上游挂了）都不能当成工具问题——
    否则「密钥失效」会被误报成「上游不支持工具」，排查时直接被带进沟里。
    """
    text = str(exc).lower()
    if "400" not in text and "422" not in text:
        return False
    return "tool" in text or "function" in text


def _tool_message(call_id: str, payload: dict) -> dict:
    return {"role": "tool", "tool_call_id": call_id, "content": tool_result_message(payload)}


def _assistant_message(text: str, calls: list[dict]) -> dict:
    return {
        "role": "assistant",
        "content": text or None,
        "tool_calls": [
            {
                "id": c["id"],
                "type": "function",
                "function": {"name": c["name"], "arguments": c["arguments"] or "{}"},
            }
            for c in calls
        ],
    }


async def answer_stream(
    question: str,
    rows: list[dict],
    history: list[dict] | None = None,
    *,
    on_usage: Callable[[dict], None] | None = None,
    on_tool: Callable[[dict], None] | None = None,
    max_rounds: int = MAX_TOOL_ROUNDS,
    extra_tools: list[dict] | None = None,
    dispatchers: dict[str, Callable] | None = None,
    prefetch_notes: list[str] | None = None,
) -> AsyncIterator[dict]:
    """产出事件：token / tool_start / tool_result / warning。

    on_tool: 每次工具执行后回调一次（落审计用），参数是结果摘要，不含代码。
    extra_tools / dispatchers: 额外工具（如运价表 SQL 查询），由调用方决定是否给、
        并负责权限（dispatcher 闭包里带上本用户的可见范围）。
    """
    messages = build_messages(question, rows, history, extra_notes=prefetch_notes)
    tools: list[dict] | None = None
    if settings.compute_enabled:
        tools = [COMPUTE_TOOL]
    if extra_tools:
        tools = [*(tools or []), *extra_tools]
    rounds = 0
    fallback_used = False

    while True:
        text_parts: list[str] = []
        calls: list[dict] = []
        try:
            async for evt in stream_chat(messages, tools=tools, on_usage=on_usage):
                if evt["type"] == "content":
                    text_parts.append(evt["text"])
                    yield {"type": "token", "t": evt["text"]}
                elif evt["type"] == "tool_calls":
                    calls = evt["calls"]
        except RuntimeError as exc:
            # 只在「还没吐过任何文字」+「确实是工具相关的 4xx」时降级，
            # 避免用户看到半句回答后又被重答一遍
            if tools and not text_parts and _is_tools_unsupported(exc):
                log.warning("上游不接受 tools，本次降级为纯文本回答：%s", exc)
                tools = None
                yield {"type": "warning", "code": "tools_unsupported",
                       "message": "本次未能使用计算工具，数值结果可能未经过执行层"}
                continue
            raise

        if not calls:
            # 工具跑过、但模型一个字都没吐（上游偶发的空响应）：
            # 撑掉工具再要一次，而不是把空白回答交给用户
            if not text_parts and rounds > 0 and not fallback_used:
                fallback_used = True
                tools = None
                log.warning("工具执行后模型未产出文字，摘掉工具重试一次")
                continue
            return

        if rounds >= max_rounds:
            log.warning("工具轮次达到上限 %d，忽略本轮 tool_calls（%d 个）", max_rounds, len(calls))
            yield {"type": "warning", "code": "tool_rounds_exhausted",
                   "message": f"计算工具已连续调用 {max_rounds} 轮，停止继续调用"}
            return

        rounds += 1
        messages.append(_assistant_message("".join(text_parts), calls))

        for call in calls:
            name = call.get("name") or ""
            raw_args = call.get("arguments") or "{}"
            yield {
                "type": "tool_start",
                "name": name,
                "args_preview": _args_preview(raw_args),
                "round": rounds,
            }
            started = time.perf_counter()
            handler = (dispatchers or {}).get(name)
            if handler is None and name == TOOL_NAME:
                handler = adispatch
            if handler is None:
                result = {"error": "unknown_tool", "detail": f"没有名为 {name} 的工具"}
            else:
                result = await handler(name, raw_args)
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            payload = {
                "type": "tool_result",
                "name": name,
                "round": rounds,
                # expr = 进程内算术（0ms），sandbox = 容器执行，error = 没能执行
                "path": result.get("path") or result.get("error") or "error",
                "duration_ms": result.get("duration_ms", elapsed_ms),
                "ok": not result.get("error") and result.get("exit_code") in (0, None),
                "value": result.get("value"),
                "stdout": (result.get("stdout") or "")[:600],
                "error": result.get("detail") or result.get("error") or "",
            }
            yield payload
            if on_tool is not None:
                try:
                    on_tool(payload)
                except Exception:  # noqa: BLE001
                    log.warning("on_tool 回调失败，忽略", exc_info=True)

            messages.append(_tool_message(call.get("id") or "", result))


def tool_audit_detail(payload: dict) -> dict:
    """审计只记「用了哪个工具、走哪条路径、耗时、成败」，不记代码原文。"""
    return {
        "tool": payload.get("name"),
        "path": payload.get("path"),
        "duration_ms": payload.get("duration_ms"),
        "ok": payload.get("ok"),
        "round": payload.get("round"),
    }


__all__ = ["answer_stream", "MAX_TOOL_ROUNDS", "tool_audit_detail", "TOOL_NAME"]
