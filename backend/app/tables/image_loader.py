"""图片 / 扫描件通道：用视觉模型把表格读成结构化 JSON。

为什么这条通道必须存在：
    运价文件里有不少是「截图 + 微信传过来的图」或扫描件，没有文本层，
    pdfplumber 和 openpyxl 都拿不到东西。真实业务里这一块占比不低。

为什么不让模型直接出「运价条目」，而是让它只出「表格结构」：
    模型擅长看版面（哪一排是表头、哪些格合并了），不擅长稳定地做业务映射。
    把它限制在「表 + 合并信息」这一层，后面的列角色、校验、透视还原全部复用
    xlsx/PDF 两条通道的同一套代码——模型出错时影响面最小。

溯源粒度：图片没有单元格坐标可指，只能到 `img:p1:r3c4`（页/行/列）。
这不如 Excel 的 "H7" 精确，所以要如实告诉用户「这是图片识别的结果」。
"""

from __future__ import annotations

import base64
import json
import logging
import re
from pathlib import Path

from .model import Cell, SheetGrid

log = logging.getLogger(__name__)

PROMPT = """你是表格结构抽取器。请把图片里的运价表转成严格 JSON，不要输出任何解释。

输出格式：
{
  "title": "表格标题（若有，否则空字符串）",
  "header_rows": 表头占几行（整数）,
  "rows": [["第一行各列文本", "..."], ["第二行各列文本", "..."]],
  "merges": [[起始行, 起始列, 结束行, 结束列], ...]
}

规则：
1. 行列都从 1 开始计数；rows 要包含表头行和所有数据行、合计行、备注行。
2. 合并单元格请在 merges 里标出，并把文字写在左上角那个格里，其它格留空字符串。
3. 看不清的字符输出 "?"，不要猜。
4. 金额只保留数字与小数点，不要千分位逗号。
5. 只输出 JSON。"""

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


TRANSCRIBE_PROMPT = """把图片里所有可见文字按阅读顺序输出，保留层级（标题、分组、条目）。

规则：
1. 只转写你真实看到的字，看不清就输出 [?]，不要猜、不要补充背景知识。
2. 图形、照片用一句话描述它是什么（例如“一张应急指挥车照片”），不要编造细节。
3. 不要输出 markdown 代码块，不要输出 JSON，直接给纯文本。"""


def _extract_json(text: str) -> dict:
    text = (text or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z]*\n?", "", text)
        text = re.sub(r"\n?```$", "", text)
    m = _JSON_RE.search(text)
    if not m:
        raise ValueError("视觉模型没有返回 JSON")
    return json.loads(m.group(0))


def _encode_image(path: Path) -> str:
    suffix = path.suffix.lower().lstrip(".")
    mime = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp", "bmp": "bmp"}.get(suffix, "png")
    return f"data:image/{mime};base64," + base64.b64encode(path.read_bytes()).decode()


def grid_from_vlm_payload(payload: dict, page: int = 1) -> SheetGrid:
    """模型 JSON → SheetGrid（纯函数，便于单测）。"""
    rows_payload = payload.get("rows") or []
    merges_payload = payload.get("merges") or []
    max_col = max((len(r) for r in rows_payload), default=0)

    rows: list[list[Cell | None]] = []
    for r, raw in enumerate(rows_payload, start=1):
        line: list[Cell | None] = []
        for c in range(1, max_col + 1):
            value = raw[c - 1] if c - 1 < len(raw) else None
            text = str(value).strip() if value is not None else ""
            if not text:
                line.append(None)
                continue
            line.append(Cell(value=text, row=r, col=c, coord=f"img:p{page}:r{r}c{c}"))
        rows.append(line)

    merges: list[tuple[int, int, int, int]] = []
    for m in merges_payload:
        try:
            r1, c1, r2, c2 = (int(x) for x in m[:4])
        except (TypeError, ValueError):
            continue
        if 1 <= r1 <= r2 <= max(len(rows), 1) and 1 <= c1 <= c2 <= max(max_col, 1):
            merges.append((r1, c1, r2, c2))

    return SheetGrid(
        name=str(payload.get("title") or f"图片第{page}页"),
        rows=rows,
        merges=merges,
        source="image",
        page=page,
    )


async def _call_vision(path: Path, prompt: str, max_tokens: int = 4000) -> str:
    """调一次视觉模型，返回正文。没有配置模型时抛 RuntimeError 让上层降级。"""
    from ..config import settings

    if not settings.vision_base_url or not settings.vision_api_key:
        raise RuntimeError(
            "未配置 VISION_BASE_URL / VISION_API_KEY，图片与扫描件无法结构化（会退化为纯文本检索）"
        )

    import httpx

    payload = {
        "model": settings.vision_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "image_url", "image_url": {"url": _encode_image(path)}},
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "temperature": 0,
        "max_tokens": max_tokens,
    }
    url = settings.vision_base_url.rstrip("/") + "/chat/completions"
    async with httpx.AsyncClient(timeout=settings.vision_timeout) as client:
        resp = await client.post(
            url, json=payload, headers={"Authorization": f"Bearer {settings.vision_api_key}"}
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"视觉模型返回 {resp.status_code}：{resp.text[:200]}")
        data = resp.json()

    content = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    if isinstance(content, list):  # 有些兼容层返回分段内容
        content = "".join(part.get("text", "") for part in content if isinstance(part, dict))
    return content


async def load_image(path: str | Path, *, page: int = 1) -> list[SheetGrid]:
    """调视觉模型抽表。识别不到表格时返回空列表（由上层决定是否降级成 OCR）。"""
    path = Path(path)
    content = await _call_vision(path, PROMPT)
    grid = grid_from_vlm_payload(_extract_json(content), page=page)
    log.info("图片表格识别完成：%s（%d 行 x %d 列）", path.name, grid.max_row, grid.max_col)
    return [grid]


async def transcribe_image(path: str | Path) -> str:
    """图片里没有表格时的降级通道：转写全部可见文字。

    为什么需要：截图/拓扑图/流程图 也是资料，直接判失败等于把用户堵在门外。
    转写出来的文本可以正常入库检索——它不能回答“20GP 多少钱”，
    但能回答“这个方案包含哪些设备”。
    """
    path = Path(path)
    text = (await _call_vision(path, TRANSCRIBE_PROMPT, max_tokens=3000)).strip()
    log.info("图片已按文字转写：%s（%d 字）", path.name, len(text))
    return text
