"""备注 / 条款的规则编译：把「备注」这类自由文本变成可执行的结构化规则。

为什么要做：运价单的价值一半在数字，一半在**没写进数字表里的约束**——
「危险品另加 300/柜」「THC 不含在报价内」「超重超过 21 吨加 80/柜」。
这些如果不结构化，下游计价的人只能靠眼睛读。

做法：先规则（覆盖 80% 的常见句式），识别不出的原样保留在 remarks 里，
不硬猜。后续可接模型做分类，但金额一定要能回指到原文片段。
"""

from __future__ import annotations

import re

# 「危险品另加 300/柜」「超重 +50/柜」「THC 120/柜不含」
SURCHARGE_RE = re.compile(
    r"(?P<name>[\u4e00-\u9fffA-Za-z]{2,12}?)\s*"
    r"(?:另加|加收|另收|加|\+)\s*"
    r"(?P<amount>\d+(?:\.\d+)?)\s*"
    r"(?P<unit>/柜|/票|/RT|/方|/吨|元/柜|USD/柜)?"
)
NOT_INCLUDED_RE = re.compile(
    r"(?P<name>[\u4e00-\u9fffA-Za-z]{2,12})\s*(?P<amount>\d+(?:\.\d+)?)?\s*"
    r"(?:/柜|/票|/RT|/方|/吨)?\s*(?:不含在报价内|不含在报价|不含|另计|自理)"
)
WEIGHT_LIMIT_RE = re.compile(
    r"(?:限重|超重)\s*(?P<limit>\d+(?:\.\d+)?)\s*(?:吨|T|KG|kg)?"
    r"(?:[，,、]?\s*(?:超出)?(?:另加|加收|加|\+)\s*(?P<amount>\d+(?:\.\d+)?))?"
)


def compile_rules(remarks: list[str]) -> list[dict]:
    """把备注文本编译成规则列表。识别不了的整句保留在 `text` 里。"""
    rules: list[dict] = []
    seen: set[tuple] = set()

    for text in remarks:
        if not text:
            continue
        matched = False
        for m in SURCHARGE_RE.finditer(text):
            key = ("surcharge", m.group("name"), m.group("amount"))
            if key in seen:
                continue
            seen.add(key)
            rules.append(
                {
                    "type": "surcharge",
                    "name": m.group("name").strip(),
                    "amount": float(m.group("amount")),
                    "unit": (m.group("unit") or "").replace("元", "").strip() or None,
                    "included": True,
                    "text": m.group(0).strip(),
                }
            )
            matched = True

        for m in NOT_INCLUDED_RE.finditer(text):
            key = ("excluded", m.group("name"))
            if key in seen:
                continue
            seen.add(key)
            rules.append(
                {
                    "type": "surcharge",
                    "name": m.group("name").strip(),
                    "amount": float(m.group("amount")) if m.group("amount") else None,
                    "unit": None,
                    "included": False,
                    "text": m.group(0).strip(),
                }
            )
            matched = True

        m = WEIGHT_LIMIT_RE.search(text)
        if m and m.group("amount"):
            key = ("weight_limit", m.group("limit"))
            if key not in seen:
                seen.add(key)
                rules.append(
                    {
                        "type": "weight_limit",
                        "limit_ton": float(m.group("limit")),
                        "amount": float(m.group("amount")),
                        "text": m.group(0).strip(),
                    }
                )
            matched = True

        if not matched:
            rules.append({"type": "note", "text": text.strip()})
    return rules
