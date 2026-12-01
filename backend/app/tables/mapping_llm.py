"""表头语义裁决 + 模板映射缓存。

两个问题一起解决：

1. **规则认不出的列**（"总价20GP"、"ALL IN 价"）—— 交给模型裁决，但**只对认不出的列调**，
   一次调用封顶 8 列；模型只从固定枚举里选，不许自由发挥。
2. **同一个模板第二次出现**—— 指纹命中就直接复用上次的裁决结果，既不调模型，
   也顺带记录「模板改版」：同一指纹的映射变了说明版式变了，要重新确认。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

log = logging.getLogger(__name__)

# 允许模型选的列角色（与 roles.py 的键保持一致，外加箱型与忽略）
ALLOWED_ROLES = (
    "origin", "dest", "carrier", "route", "currency",
    "valid_from", "valid_to", "validity",
    "surcharge_name", "remark", "container_type", "price",
    "box:20GP", "box:40GP", "box:40HQ", "box:45HQ", "box:20RF", "box:40RF",
    "ignore",
)

PROMPT = """你在给运价表的列做语义归类。下面给出列名和该列的几个真实样例值。

只能从这些标签里选一个：
origin（起运港） dest（目的港） carrier（船司） route（航线） currency（币种）
valid_from（生效日） valid_to（失效日） validity（有效期区间）
surcharge_name（附加费名称） remark（备注） container_type（箱型维度） price（价格）
box:20GP box:40GP box:40HQ box:45HQ box:20RF box:40RF（具体箱型的价格列）
ignore（与运价无关，忽略）

输出严格 JSON：{"columns": [{"index": 0, "role": "origin", "reason": "短说明"}]}
index 是输入里列的序号（从 0 开始）。拿不准就选 ignore，不要编。"""


def _cache_file(cache_dir: str, template_fp: str) -> Path:
    return Path(cache_dir) / f"{template_fp}.json"


def load_template_mapping(cache_dir: str, template_fp: str) -> dict[str, str] | None:
    """按模板指纹取回上次的「列名 → 角色」映射。"""
    path = _cache_file(cache_dir, template_fp)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data.get("mapping") or None
    except (OSError, json.JSONDecodeError):
        log.warning("模板缓存损坏，忽略：%s", path)
        return None


def save_template_mapping(cache_dir: str, template_fp: str, mapping: dict[str, str]) -> None:
    path = _cache_file(cache_dir, template_fp)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"template_fp": template_fp, "mapping": mapping}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
    except OSError:
        log.warning("模板缓存写入失败：%s", path)


def parse_arbitration(text: str, count: int) -> list[dict]:
    """解析模型返回（纯函数，便于单测）。返回 [{"index", "role"}]，过滤非法值。"""
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0]
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except json.JSONDecodeError:
        return []

    out: list[dict] = []
    for item in data.get("columns") or []:
        try:
            idx = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        role = str(item.get("role") or "").strip()
        if 0 <= idx < count and role in ALLOWED_ROLES and role != "ignore":
            out.append({"index": idx, "role": role})
    return out


async def arbitrate_columns(headers: list, samples: dict[int, list[str]]) -> list[dict]:
    """对没识别出来的列调一次模型。失败不影响主流程，只是这些列继续留在 warn 里。"""
    from ..config import settings

    if not headers or not settings.table_llm_arbitration:
        return []
    if not settings.llm_base_url or not settings.llm_api_key:
        return []

    import httpx

    payload_rows = []
    for i, h in enumerate(headers):
        payload_rows.append(
            {
                "index": i,
                "header": h.label,
                "samples": (samples.get(h.col) or [])[:3],
            }
        )
    user = "待归类的列：\n" + json.dumps(payload_rows, ensure_ascii=False, indent=2)

    url = settings.llm_base_url.rstrip("/") + "/chat/completions"
    try:
        async with httpx.AsyncClient(timeout=60) as client:
            resp = await client.post(
                url,
                json={
                    "model": settings.llm_model,
                    "messages": [
                        {"role": "system", "content": PROMPT},
                        {"role": "user", "content": user},
                    ],
                    "temperature": 0,
                    "max_tokens": 800,
                },
                headers={"Authorization": f"Bearer {settings.llm_api_key}"},
            )
        if resp.status_code >= 400:
            log.warning("列角色裁决失败：HTTP %s", resp.status_code)
            return []
        content = (resp.json().get("choices") or [{}])[0].get("message", {}).get("content") or ""
        decided = parse_arbitration(content, len(headers))
        log.info("列角色裁决：%d 列判定成功", len(decided))
        return decided
    except Exception as exc:  # noqa: BLE001
        log.warning("列角色裁决异常，忽略：%s", exc)
        return []
