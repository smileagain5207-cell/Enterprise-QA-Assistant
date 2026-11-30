"""把计算执行包成一个工具（function calling / MCP 都能用）。

和「为什么需要沙箱」是同一个答案：模型算不准，但模型能写对代码。
所以给模型的不是「自己算」的权限，而是「提一个计算方案，由执行层把数算准」的能力。

接法（OpenAI 兼容接口）：
    resp = client.chat.completions.create(..., tools=[COMPUTE_TOOL])
    for call in resp.choices[0].message.tool_calls or []:
        result = dispatch(call.function.name, json.loads(call.function.arguments))

接法（MCP）：把 `run_compute` 注册成 MCP tool 即可，参数名保持一致。
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from .service import ComputeUnavailable, compute

TOOL_NAME = "run_compute"

DESCRIPTION = (
    "执行一段 Python 计算代码并返回 stdout。凡是涉及精确数值计算（求和、税率、环比、统计），"
    "必须调用本工具，不要自己口算。"
    "限制：无网络、根文件系统只读、非 root、内存 256MB、默认超时 5 秒；"
    "只能 import 纯计算模块（math/json/statistics/datetime/pandas 等）；"
    "输入数据通过 data 传入，代码里用 DATA 访问；结果请 print(json.dumps(...)) 输出。"
)

COMPUTE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": (
                        "完整可执行的 Python 代码；输入数据从 DATA 变量读取，结果用 "
                        "print(json.dumps(...)) 输出。若只是纯算术表达式（如 (1+2)*3），"
                        "也可以直接传表达式，执行层会自动走不起容器的快路径。"
                    ),
                },
                "data": {
                    "type": "object",
                    "description": "传给代码的数据，代码里以 DATA 访问",
                },
                "timeout_ms": {
                    "type": "integer",
                    "description": "执行超时（毫秒），默认 5000，上限 30000",
                    "minimum": 100,
                    "maximum": 30000,
                },
            },
            "required": ["code"],
        },
    },
}


async def run_compute(code: str, data: Any = None, timeout_ms: int = 5000) -> dict:
    try:
        return await compute(code=code, data=data, mode="auto", timeout_ms=timeout_ms)
    except ComputeUnavailable as exc:
        return {"error": "unavailable", "detail": str(exc)}
    except ValueError as exc:
        return {"error": "invalid", "detail": str(exc)}


def dispatch(name: str, arguments: dict) -> dict:
    """同步分派（agent 循环里拿到 tool_call 直接丢进来）。"""
    if name != TOOL_NAME:
        return {"error": f"unknown tool: {name}"}
    return asyncio.run(run_compute(**arguments))


def tool_result_message(result: dict) -> str:
    """把执行结果压成回灌给模型的一行 JSON（只带模型需要看的字段）。"""
    return json.dumps(
        {
            "path": result.get("path"),
            "stdout": result.get("stdout", "")[:4000],
            "exit_code": result.get("exit_code"),
            "timed_out": result.get("timed_out", False),
            "stderr": (result.get("stderr") or "")[:500],
        },
        ensure_ascii=False,
    )
