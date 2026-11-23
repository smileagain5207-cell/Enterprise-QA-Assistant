"""引用编号校验。

背景：提示词要求模型用 [1][2] 标注引用，但模型可能写出 [7]（只有 6 条资料）。
用户一眼就能看出“这个引用不存在”，比答错更伤信任，所以在落库前做一次校验。

策略：
  * 流式回答无法回改已经发出的 token，因此不重写正文；
  * 在 done 之前发一个 warnings 事件，前端可提示“回答中有 N 处引用超出范围”；
  * 同时把结果记进 search_logs/日志，便于统计模型幻觉率。
"""

from __future__ import annotations

import re

_REF_RE = re.compile(r"\[(\d{1,3})\]")


def extract_refs(text: str) -> list[int]:
    """按出现顺序提取引用编号（去重保序）。"""
    seen: list[int] = []
    for m in _REF_RE.finditer(text or ""):
        n = int(m.group(1))
        if n not in seen:
            seen.append(n)
    return seen


def check_refs(text: str, n_citations: int) -> dict:
    """校验引用编号是否落在 1..n_citations 范围内。"""
    refs = extract_refs(text)
    invalid = [r for r in refs if r < 1 or r > n_citations]
    return {
        "refs": refs,
        "invalid": invalid,
        "valid_count": len([r for r in refs if 1 <= r <= n_citations]),
        "n_citations": n_citations,
        "ok": not invalid,
    }
