"""工具链路测试：分片合并、工具循环、降级与上限。

这些用例全部不依赖真实 LLM，也不启动容器 —— 用假的 stream_chat 驱动循环，
用假的 adispatch 验证「工具结果被正确回灌」。
"""

from __future__ import annotations

import json

import pytest

from app.rag import agent
from app.rag.generate import merge_tool_delta


# ── 1. tool_calls 分片合并（最容易出错的一段） ──────────────────────────
def test_merge_tool_delta_across_chunks() -> None:
    acc: dict[int, dict] = {}
    # 真实上游会把一次调用切成多片：id 只在首片，arguments 分三片
    merge_tool_delta(acc, {"index": 0, "id": "call_1", "function": {"name": "run_compute"}})
    merge_tool_delta(acc, {"index": 0, "function": {"arguments": '{"code": "(1+'}})
    merge_tool_delta(acc, {"index": 0, "function": {"arguments": "2)*3"}})
    merge_tool_delta(acc, {"index": 0, "function": {"arguments": '"}'}})

    assert list(acc) == [0]
    assert acc[0]["id"] == "call_1"
    assert acc[0]["name"] == "run_compute"
    assert json.loads(acc[0]["arguments"]) == {"code": "(1+2)*3"}


def test_merge_tool_delta_parallel_calls_keep_order() -> None:
    acc: dict[int, dict] = {}
    merge_tool_delta(acc, {"index": 1, "id": "b", "function": {"name": "run_compute", "arguments": "{}"}})
    merge_tool_delta(acc, {"index": 0, "id": "a", "function": {"name": "run_compute", "arguments": "{}"}})
    assert [acc[i]["id"] for i in sorted(acc)] == ["a", "b"]


# ── 2. 工具循环：一次调用 → 回灌 → 继续生成 ─────────────────────────────
@pytest.fixture()
def fake_llm(monkeypatch):
    """按轮次返回预设事件，并记录每轮收到的 messages / tools。"""
    rounds: list[list[dict]] = []
    calls_seen: list[dict] = []

    def make(script):
        async def fake_stream_chat(messages, tools=None, on_usage=None):
            calls_seen.append({"messages": list(messages), "tools": tools})
            step = script[len(calls_seen) - 1]
            for evt in step:
                yield evt

        monkeypatch.setattr(agent, "stream_chat", fake_stream_chat)
        return calls_seen

    return make, rounds


@pytest.mark.asyncio
async def test_tool_call_is_executed_and_fed_back(fake_llm, monkeypatch) -> None:
    make, _ = fake_llm
    calls_seen = make(
        [
            [
                {"type": "content", "text": "我算一下。"},
                {"type": "tool_calls", "calls": [
                    {"id": "c1", "name": "run_compute", "arguments": '{"code": "(1+2)*3"}'}
                ]},
            ],
            [{"type": "content", "text": "结果是 9。"}],
        ]
    )
    executed: list[tuple[str, object]] = []

    async def fake_adispatch(name, arguments):
        executed.append((name, arguments))
        return {"path": "expr", "value": 9.0, "duration_ms": 0, "exit_code": 0, "stdout": "", "stderr": ""}

    monkeypatch.setattr(agent, "adispatch", fake_adispatch)

    events = [e async for e in agent.answer_stream("三乘三多少", [{"content": "资料"}])]

    kinds = [e["type"] for e in events]
    assert kinds == ["token", "tool_start", "tool_result", "token"]
    assert [e["t"] for e in events if e["type"] == "token"] == ["我算一下。", "结果是 9。"]

    result = next(e for e in events if e["type"] == "tool_result")
    assert result["path"] == "expr"
    assert result["ok"] is True
    assert result["value"] == 9.0

    # 工具被真实执行，且第二轮里带着 tool 结果
    assert executed == [("run_compute", '{"code": "(1+2)*3"}')]
    second_round = calls_seen[1]["messages"]
    assert second_round[-1]["role"] == "tool"
    assert second_round[-1]["tool_call_id"] == "c1"
    assert json.loads(second_round[-1]["content"])["stdout"] == ""
    # assistant 消息要带 tool_calls，否则上游会报「tool 消息缺少对应调用」
    assert second_round[-2]["role"] == "assistant"
    assert second_round[-2]["tool_calls"][0]["function"]["name"] == "run_compute"


@pytest.mark.asyncio
async def test_no_tool_calls_means_single_round(fake_llm) -> None:
    make, _ = fake_llm
    calls_seen = make([[{"type": "content", "text": "直接回答"}]])
    events = [e async for e in agent.answer_stream("问题", [{"content": "资料"}])]
    assert [e["type"] for e in events] == ["token"]
    assert len(calls_seen) == 1


@pytest.mark.asyncio
async def test_tool_rounds_are_capped(fake_llm, monkeypatch) -> None:
    """模型每轮都要调工具：第 3 轮不再执行，直接收尾（防止无限循环烧钱）。"""
    make, _ = fake_llm
    tool_only = [
        {"type": "tool_calls", "calls": [{"id": "c", "name": "run_compute", "arguments": "{}"}]}
    ]
    calls_seen = make([tool_only, tool_only, tool_only, tool_only])

    async def fake_adispatch(name, arguments):
        return {"path": "expr", "value": 1, "exit_code": 0}

    monkeypatch.setattr(agent, "adispatch", fake_adispatch)

    events = [e async for e in agent.answer_stream("问题", [{"content": "资料"}], max_rounds=2)]

    assert len(calls_seen) == 3                     # 2 轮执行 + 1 轮被拒绝
    assert sum(1 for e in events if e["type"] == "tool_start") == 2
    assert any(e["type"] == "warning" and e["code"] == "tool_rounds_exhausted" for e in events)


@pytest.mark.asyncio
async def test_tool_failure_is_fed_back_not_raised(fake_llm, monkeypatch) -> None:
    """工具超时/被策略拒绝时，错误回灌给模型，整条问答不挂。"""
    make, _ = fake_llm
    make(
        [
            [{"type": "tool_calls", "calls": [{"id": "c1", "name": "run_compute", "arguments": "{}"}]}],
            [{"type": "content", "text": "这段代码被安全策略拒绝了，我换个写法。"}],
        ]
    )

    async def fail_adispatch(name, arguments):
        return {"error": "invalid", "detail": "模块 'os' 不在白名单内"}

    monkeypatch.setattr(agent, "adispatch", fail_adispatch)

    events = [e async for e in agent.answer_stream("问题", [{"content": "资料"}])]
    result = next(e for e in events if e["type"] == "tool_result")
    assert result["ok"] is False
    assert result["path"] == "invalid"
    assert "白名单" in result["error"]
    assert any(e["type"] == "token" and "换个写法" in e["t"] for e in events)


@pytest.mark.asyncio
async def test_tools_unsupported_falls_back_to_plain_text(fake_llm, monkeypatch) -> None:
    """上游 400（不支持 tools）→ 摘掉工具重试，而不是让问答失败。"""
    seen: list[bool] = []

    async def fake_stream_chat(messages, tools=None, on_usage=None):
        seen.append(bool(tools))
        if tools:
            raise RuntimeError("LLM 接口返回 400：tools is not supported")
        yield {"type": "content", "text": "退回纯文本回答"}

    monkeypatch.setattr(agent, "stream_chat", fake_stream_chat)

    events = [e async for e in agent.answer_stream("问题", [{"content": "资料"}])]

    assert seen == [True, False]
    assert any(e["type"] == "warning" and e["code"] == "tools_unsupported" for e in events)
    assert [e["t"] for e in events if e["type"] == "token"] == ["退回纯文本回答"]


@pytest.mark.asyncio
async def test_compute_disabled_never_passes_tools(fake_llm, monkeypatch) -> None:
    make, _ = fake_llm
    calls_seen = make([[{"type": "content", "text": "回答"}]])
    monkeypatch.setattr(agent.settings, "compute_enabled", False)
    _ = [e async for e in agent.answer_stream("问题", [{"content": "资料"}])]
    assert calls_seen[0]["tools"] is None


@pytest.mark.asyncio
async def test_auth_error_is_not_treated_as_tools_unsupported() -> None:
    """401（密钥失效）不能被当成「上游不支持 tools」——否则会误导排查方向。"""
    assert agent._is_tools_unsupported(RuntimeError("LLM 接口返回 401：Authentication Fails")) is False
    assert agent._is_tools_unsupported(RuntimeError("LLM 接口返回 429：rate limit")) is False
    assert agent._is_tools_unsupported(RuntimeError("LLM 接口返回 502：bad gateway")) is False
    assert agent._is_tools_unsupported(
        RuntimeError('LLM 接口返回 400：{"error":"tools is not supported"}')
    ) is True


@pytest.mark.asyncio
async def test_empty_answer_after_tool_triggers_retry(fake_llm, monkeypatch) -> None:
    """工具跑完但模型没吐字（上游空响应）→ 摘工具重试，不能把空白回答丢给用户。"""
    make, _ = fake_llm
    calls_seen = make(
        [
            [{"type": "tool_calls", "calls": [{"id": "c1", "name": "run_compute", "arguments": "{}"}]}],
            [],                                                   # 空响应
            [{"type": "content", "text": "退化后的回答"}],
        ]
    )

    async def ok(name, arguments):
        return {"path": "expr", "value": 1, "exit_code": 0}

    monkeypatch.setattr(agent, "adispatch", ok)

    events = [e async for e in agent.answer_stream("问题", [{"content": "资料"}])]
    assert [e["t"] for e in events if e["type"] == "token"] == ["退化后的回答"]
    assert calls_seen[2]["tools"] is None      # 第三次调用不再带工具


def test_tool_audit_detail_has_no_code() -> None:
    detail = agent.tool_audit_detail(
        {"name": "run_compute", "path": "sandbox", "duration_ms": 700, "ok": True, "round": 1}
    )
    assert detail == {"tool": "run_compute", "path": "sandbox", "duration_ms": 700, "ok": True, "round": 1}
    assert "code" not in json.dumps(detail)
