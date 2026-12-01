"""把结构化运价表包成一个工具：模型想「求和 / 筛价 / 排名」就调 SQL，而不是读文本。

为什么值得单独做一个工具：
    向量检索是 top-k 采样，聚合必然漏行（实测 40 行表求部门合计差 2.3 倍）。
    结构化数据已经落在 doc_rate_rows 里，一次 SQL 就能算准，模型只需要
    把用户的自然语言翻译成「箱型 + 船司 + 港口 + 有效期」这几个参数。

权限口径：
    工具只允许查「本次检索命中的文档」（doc_ids 由上层传入，且已经过 ACL 过滤）。
    也就是说，越权文档即使有运价表，也不会因为模型换了参数而被查到。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

TOOL_NAME = "query_rate_table"

DESCRIPTION = (
    "查询结构化运价表（来自 Excel/PDF 报价单，已按单元格解析入库）。"
    "凡是涉及运价的求和、平均、计数、最低/最高价、按航线或船司筛选、按有效期过滤，"
    "必须调用本工具，不要在文本里自己累加——检索文本只是片段，而且每份文件的合计"
    "只代表那一份文件，跨文件的问题直接看文本会算错。"
)

RATE_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": DESCRIPTION,
        "parameters": {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["aggregate", "list"],
                    "description": "aggregate=求和/计数/最值；list=列出明细（最多 50 条）",
                },
                "box": {
                    "type": "string",
                    "description": "箱型，如 20GP / 40GP / 40HQ；aggregate 时必填",
                },
                "carrier": {"type": "string", "description": "船司，如 MAERSK / COSCO"},
                "origin": {"type": "string", "description": "起运港，如 上海"},
                "dest": {"type": "string", "description": "目的港，如 洛杉矶"},
                "valid_on": {
                    "type": "string",
                    "description": "只看这一天有效的报价，格式 YYYY-MM-DD",
                },
                "limit": {"type": "integer", "description": "list 时返回条数，默认 20，上限 50"},
            },
            "required": ["action"],
        },
    },
}


def _parse_args(arguments: Any) -> dict:
    if isinstance(arguments, str):
        try:
            return json.loads(arguments or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError(f"参数不是合法 JSON：{exc}") from exc
    if isinstance(arguments, dict):
        return arguments
    raise ValueError("参数必须是对象")


async def run_rate_query(
    pool,
    doc_ids: list[uuid.UUID],
    arguments: Any,
    *,
    max_limit: int = 50,
) -> dict:
    """执行一次运价查询，返回统一形状的结果（path=sql，便于前端与其他工具一致展示）。"""
    from .store import query_rates

    started = time.perf_counter()
    try:
        args = _parse_args(arguments)
    except ValueError as exc:
        return {"error": "bad_arguments", "detail": str(exc), "path": "sql", "duration_ms": 0}

    action = (args.get("action") or "aggregate").lower()
    common = {
        "doc_ids": doc_ids,
        "carrier": args.get("carrier") or None,
        "origin": args.get("origin") or None,
        "dest": args.get("dest") or None,
        "valid_on": args.get("valid_on") or None,
    }

    try:
        if action == "aggregate":
            box = (args.get("box") or "").strip().upper()
            if not box:
                return {"error": "bad_arguments", "detail": "aggregate 需要 box",
                        "path": "sql", "duration_ms": 0}
            # 聚合要带筛选条件，所以走 list 再在 Python 侧汇总：
            # 行数只有几百，比拼接动态 SQL 更简单，也不会引入注入面
            rows = await query_rates(pool, box=box, limit=1000, **common)
            prices = [float(r["box_prices"][box]) for r in rows if r["box_prices"].get(box) is not None]
            stats = (
                {"count": len(prices), "total": round(sum(prices), 2),
                 "min": min(prices), "max": max(prices)}
                if prices else {"count": 0}
            )
            payload = {"action": "aggregate", "box": box, **stats,
                       "samples": [{"carrier": r["carrier"], "origin": r["origin"],
                                    "dest": r["dest"], "price": r["box_prices"][box],
                                    "provenance": r["provenance"]} for r in rows[:3]]}
        elif action == "list":
            limit = min(int(args.get("limit") or 20), max_limit)
            rows = await query_rates(pool, limit=limit, **common)
            payload = {
                "action": "list",
                "count": len(rows),
                "rows": [
                    {
                        "carrier": r["carrier"], "origin": r["origin"], "dest": r["dest"],
                        "currency": r["currency"], "box_prices": r["box_prices"],
                        "valid_from": str(r["valid_from"]) if r["valid_from"] else None,
                        "valid_to": str(r["valid_to"]) if r["valid_to"] else None,
                        "provenance": r["provenance"],
                    }
                    for r in rows
                ],
            }
        else:
            return {"error": "bad_arguments", "detail": f"未知 action：{action}",
                    "path": "sql", "duration_ms": 0}
    except Exception as exc:  # noqa: BLE001
        return {"error": "query_failed", "detail": str(exc)[:200], "path": "sql",
                "duration_ms": int((time.perf_counter() - started) * 1000)}

    return {
        "path": "sql",
        "value": payload.get("total", payload.get("count")),
        "stdout": json.dumps(payload, ensure_ascii=False),
        "exit_code": 0,
        "duration_ms": int((time.perf_counter() - started) * 1000),
    }
