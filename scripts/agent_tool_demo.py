"""端到端验收：假上游 LLM + 真 stream_chat + 真 compute（跑完即删）。

假的只是一个返回 OpenAI 兼容 SSE 的本地服务；链路上的解析、分片合并、
工具执行、结果回灌、二次生成全部是真实代码。
"""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time
from pathlib import Path

# 脚本位于 scripts/，应用代码在 backend/
BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
sys.stdout.reconfigure(encoding="utf-8")

import uvicorn  # noqa: E402
from fastapi import FastAPI, Request  # noqa: E402
from fastapi.responses import StreamingResponse  # noqa: E402

STATE = {"requests": 0}


def _chunk(delta: dict, finish: str | None = None) -> str:
    body = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    return f"data: {json.dumps(body, ensure_ascii=False)}\n\n"


app = FastAPI()


@app.post("/v1/chat/completions")
async def completions(request: Request):
    payload = await request.json()
    STATE["requests"] += 1
    has_tool_msg = any(m.get("role") == "tool" for m in payload["messages"])

    async def gen():
        if not has_tool_msg:
            # 第一轮：先说话，再要求调工具（模拟真实模型的 tool_call）
            yield _chunk({"content": "我算一下。"})
            await asyncio.sleep(0.01)
            yield _chunk(
                {
                    "tool_calls": [
                        {
                            "index": 0,
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "run_compute",
                                "arguments": '{"code": "(128400 + 96000) * 0.06"',
                            },
                        }
                    ]
                }
            )
            yield _chunk(
                {"tool_calls": [{"index": 0, "function": {"arguments": "}"}}]}
            )
        else:
            tool_msg = next(m for m in payload["messages"] if m.get("role") == "tool")
            data = json.loads(tool_msg["content"])
            got = data.get("value")
            if got is None:
                got = data.get("stdout") or data.get("detail") or "(无结果)"
            yield _chunk({"content": f"两项合计的税额是 {got} 元。"})
        yield _chunk({}, finish="stop")
        yield (
            "data: "
            + json.dumps({"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 30}})
            + "\n\n"
        )
        yield "data: [DONE]\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream")


def free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def main() -> None:
    from app import config
    from app.rag.agent import answer_stream

    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    for _ in range(100):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.05)

    config.settings.llm_base_url = f"http://127.0.0.1:{port}/v1"
    config.settings.llm_api_key = "fake"
    config.settings.llm_model = "fake-model"

    print(f"上游假 LLM：http://127.0.0.1:{port}/v1  （compute_enabled={config.settings.compute_enabled}）")
    print("-" * 70)
    t0 = time.perf_counter()
    async for evt in answer_stream("三份合同的税额合计是多少？", [{"filename": "合同.pdf", "content": "金额 128400 与 96000，税率 6%"}]):
        kind = evt["type"]
        if kind == "token":
            print(f"[token]       {evt['t']}")
        elif kind == "tool_start":
            print(f"[tool_start]  {evt['name']}  args={evt['args_preview'][:60]}  round={evt['round']}")
        elif kind == "tool_result":
            print(
                f"[tool_result] path={evt['path']} ok={evt['ok']} "
                f"{evt['duration_ms']}ms value={evt['value']!r} stdout={evt['stdout'][:40]!r}"
            )
        else:
            print(f"[{kind}] {evt}")
    print("-" * 70)
    print(f"总耗时 {int((time.perf_counter() - t0) * 1000)}ms · 上游请求次数 {STATE['requests']}")


asyncio.run(main())
