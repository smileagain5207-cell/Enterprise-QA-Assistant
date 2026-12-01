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
    """同步分派（脚本/同步场景用；异步链路请用 adispatch）。"""
    if name != TOOL_NAME:
        return {"error": f"unknown tool: {name}"}
    return asyncio.run(run_compute(**arguments))


async def adispatch(name: str, arguments: Any) -> dict:
    """异步分派（agent 循环里用）。arguments 可以是已解析好的 dict，也可以是 JSON 字符串。"""
    if name != TOOL_NAME:
        return {"error": "unknown_tool", "detail": f"没有名为 {name} 的工具"}
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            return {"error": "bad_arguments", "detail": f"参数不是合法 JSON：{exc}"}
    if not isinstance(arguments, dict):
        return {"error": "bad_arguments", "detail": "参数必须是对象"}
    code = arguments.get("code")
    if not isinstance(code, str) or not code.strip():
        return {"error": "bad_arguments", "detail": "缺少 code"}
    try:
        return await run_compute(
            code=code,
            data=arguments.get("data"),
            timeout_ms=int(arguments.get("timeout_ms") or 5000),
        )
    except (TypeError, ValueError) as exc:
        return {"error": "bad_arguments", "detail": str(exc)}


def tool_result_message(result: dict) -> str:
    """把执行结果压成回灌给模型的一行 JSON（只带模型需要看的字段）。

    两个分支都要带「结果本体」：
      * 表达式快路径的值在 `value`（没有 stdout）；
      * 容器路径的值在 `stdout`。
    只带 stdout 会让模型在表达式路径上收到空输出，白白丢掉算好的数。
    """
    payload = {
        "path": result.get("path"),
        "value": result.get("value"),
        "stdout": (result.get("stdout") or "")[:4000],
        "exit_code": result.get("exit_code"),
        "timed_out": result.get("timed_out", False),
        "stderr": (result.get("stderr") or "")[:500],
    }
    if result.get("error"):
        payload["error"] = result["error"]
        payload["detail"] = result.get("detail")
    return json.dumps(payload, ensure_ascii=False)
