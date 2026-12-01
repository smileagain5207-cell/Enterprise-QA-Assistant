"""结构化解析的入口：选通道 → 还原表格 → 组装运价条目 → 出指标。

对外两个入口：
    parse_rate_file_async() —— 完整能力（xlsx / xls / 文本层 PDF / 图片 / 扫描件 PDF，
        带模板缓存与模型裁决），索引流水线与 CLI 都用它；
    parse_rate_file()       —— 同步版，只覆盖 xlsx / xls / 文本层 PDF（不调模型），
        给单测和不想要网络依赖的脚本用。

返回的东西同时服务三个用途：落库（SQL 聚合/导出）、文本化（写进 chunks 给 RAG）、
评测（issues / metrics 给回放脚本算准确率与人工复核率）。
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from pathlib import Path

from ..config import settings
from .build import build_records, template_fingerprint, textify
from .mapping_llm import arbitrate_columns, load_template_mapping, save_template_mapping
from .model import SheetGrid, Table2D
from .reconstruct import build_table
from .schema import RateTable

log = logging.getLogger(__name__)

XLSX_SUFFIX = {".xlsx", ".xlsm"}
XLS_SUFFIX = {".xls"}
PDF_SUFFIX = {".pdf"}
IMAGE_SUFFIX = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
SUPPORTED = XLSX_SUFFIX | XLS_SUFFIX | PDF_SUFFIX | IMAGE_SUFFIX


@dataclass
class ParseResult:
    path: str
    source: str
    template_fp: str
    tables: list[RateTable] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    sheets: list[str] = field(default_factory=list)
    template_hit: bool = False          # 是否命中模板缓存（命中 = 没调模型）
    arbitrated_columns: int = 0         # 模型裁决成功的列数
    ocr_only: bool = False              # 没识别到表格，内容来自 OCR 转写

    @property
    def records(self) -> int:
        return sum(len(t.records) for t in self.tables)

    @property
    def errors(self) -> list:
        return [i for t in self.tables for i in t.issues if i.level == "error"]

    @property
    def warnings(self) -> list:
        return [i for t in self.tables for i in t.issues if i.level == "warn"]

    @property
    def needs_review(self) -> bool:
        """有 error 级问题就转人工：脏数据不许进价格库。"""
        return bool(self.errors)

    def metrics(self) -> dict:
        return {
            "source": self.source,
            "template_fp": self.template_fp,
            "template_hit": self.template_hit,
            "arbitrated_columns": self.arbitrated_columns,
            "ocr_only": self.ocr_only,
            "sheets": len(self.sheets),
            "tables": len(self.tables),
            "records": self.records,
            "errors": len(self.errors),
            "warnings": len(self.warnings),
            "needs_review": self.needs_review,
        }

    def to_json(self) -> dict:
        return {
            "path": Path(self.path).name,
            "source": self.source,
            "template_fp": self.template_fp,
            "metrics": self.metrics(),
            "tables": [t.model_dump() for t in self.tables],
        }


# ── 通道选择 ──────────────────────────────────────────────────────────
def _load_sync(path: Path) -> list[SheetGrid]:
    suffix = path.suffix.lower()
    if suffix in XLSX_SUFFIX:
        from .xlsx_loader import load_xlsx

        return load_xlsx(path)
    if suffix in XLS_SUFFIX:
        from .xls_loader import load_xls

        return load_xls(path)
    if suffix in PDF_SUFFIX:
        from .pdf_loader import load_pdf

        return load_pdf(path)
    raise ValueError(f"不支持的格式：{suffix}（支持 {sorted(SUPPORTED)}）")


def _render_pdf_pages(path: Path, limit: int = 3) -> list[Path]:
    """扫描件 PDF → 逐页 PNG（喂视觉模型）。只渲染前几页，避免一上来就烧钱。"""
    import fitz

    out: list[Path] = []
    tmp_dir = Path(settings.table_cache_dir) / "_pages"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    with fitz.open(str(path)) as doc:
        for i, page in enumerate(doc, start=1):
            if i > limit:
                log.warning("PDF 页数超过 %d，仅处理前 %d 页（扫描件通道）", limit, limit)
                break
            target = tmp_dir / f"{path.stem}-p{i}.png"
            page.get_pixmap(dpi=144).save(str(target))
            out.append(target)
    return out


async def _load_async(path: Path) -> list[SheetGrid]:
    suffix = path.suffix.lower()
    if suffix in IMAGE_SUFFIX:
        from .image_loader import load_image

        return await load_image(path)
    if suffix in PDF_SUFFIX:
        grids = await asyncio.to_thread(_load_sync, path)
        if grids:
            return grids
        # 没有文本层 → 渲染成图片走视觉模型
        pages = await asyncio.to_thread(_render_pdf_pages, path)
        if not pages:
            return []
        from .image_loader import load_image

        out: list[SheetGrid] = []
        for i, png in enumerate(pages, start=1):
            try:
                out.extend(await load_image(png, page=i))
            except RuntimeError as exc:
                log.warning("扫描件识别失败（第 %d 页）：%s", i, exc)
                break
        return out
    return await asyncio.to_thread(_load_sync, path)


# ── 主流程 ────────────────────────────────────────────────────────────
def _collect_samples(tables: list[Table2D], headers) -> dict[int, list[str]]:
    """给模型裁决用的样例值：每列取前 3 个数据格。"""
    samples: dict[int, list[str]] = {}
    for table in tables:
        for h in headers:
            values = samples.setdefault(h.col, [])
            for row in table.data_rows:
                if len(row) >= h.col and row[h.col - 1] and row[h.col - 1].value is not None:
                    text = str(row[h.col - 1].value).strip()
                    if text and text not in values:
                        values.append(text)
                if len(values) >= 3:
                    break
    return samples


def _pass(tables: list[Table2D], grids: list[SheetGrid], doc_name: str,
          extra_roles: dict[str, str] | None) -> list[RateTable]:
    out: list[RateTable] = []
    for table, grid in zip(tables, grids, strict=False):
        out.append(build_records(table, grid, doc_name=doc_name, extra_roles=extra_roles))
    return out


async def _fallback_transcribe(path: Path, source: str) -> str:
    """没有表格时的降级：把图片/扫描件转成可检索文字。

    不抛错的原因：截图、拓扑图、流程图也是资料。直接判失败等于把用户堵在门外；
    转写后它不能回答“20GP 多少钱”，但能回答“这个方案包含哪些设备”。
    """
    from .image_loader import transcribe_image

    try:
        if source == "image":
            return await transcribe_image(path)
        if source == "pdf":
            pages = await asyncio.to_thread(_render_pdf_pages, path, 2)
            parts = [await transcribe_image(png) for png in pages]
            return "\n\n".join(p for p in parts if p.strip())
    except RuntimeError as exc:
        log.warning("图片文字转写失败（降级为无内容）：%s", exc)
    return ""


async def parse_rate_file_async(path: str | Path) -> ParseResult:
    """完整通道。先本地规则，认不出的列交模型裁决一次，并把结果按模板指纹缓存。"""
    path = Path(path)
    grids = await _load_async(path)
    source = grids[0].source if grids else "unknown"

    tables_2d: list[Table2D] = []
    used_grids: list[SheetGrid] = []
    for grid in grids:
        table = build_table(grid)
        if not table.headers or not table.data_rows:
            log.info("%s / %s：没有数据行，跳过", path.name, grid.name)
            continue
        tables_2d.append(table)
        used_grids.append(grid)

    fp = template_fingerprint(
        source,
        [path.stem] if source == "image" else [g.name for g in grids],
        tables_2d,
        use_header_text=(source != "image"),
    )
    cached_map = load_template_mapping(settings.table_cache_dir, fp) or {}

    rate_tables = _pass(tables_2d, used_grids, path.name, cached_map or None)
    result = ParseResult(
        path=str(path), source=source, template_fp=fp,
        tables=rate_tables, sheets=[g.name for g in grids],
        template_hit=bool(cached_map),
    )

    # 还有没认出来的列 → 调一次模型（每张表封顶 8 列）
    unresolved = [i for t in rate_tables for i in t.issues if i.code == "column_unmapped"]
    if unresolved and not cached_map:
        headers = [h for t in tables_2d for h in t.headers
                   if any(i.message.startswith(f"列「{h.label}」") for i in unresolved)][:8]
        if headers:
            decisions = await arbitrate_columns(
                headers, _collect_samples(tables_2d, headers)
            )
            if decisions:
                mapping = {h.label: d["role"] for d in decisions for h in [headers[d["index"]]]}
                save_template_mapping(settings.table_cache_dir, fp, mapping)
                rate_tables = _pass(tables_2d, used_grids, path.name, mapping)
                result.tables = rate_tables
                result.arbitrated_columns = len(mapping)
                result.template_hit = False

    result.texts = textify(result.tables, path.name)
    if not result.texts:
        # 没有表格 → 降级成 OCR 文本（图片/扫描件），不让整份文件失败
        text = await _fallback_transcribe(path, source)
        if text.strip():
            result.texts = [text.strip()]
            result.ocr_only = True
    return result


def parse_rate_file(path: str | Path) -> ParseResult:
    """同步版：不调模型、不处理图片（单测/离线脚本用）。"""
    path = Path(path)
    grids = _load_sync(path)
    source = grids[0].source if grids else "unknown"

    tables_2d: list[Table2D] = []
    used: list[SheetGrid] = []
    for grid in grids:
        table = build_table(grid)
        if not table.headers or not table.data_rows:
            continue
        tables_2d.append(table)
        used.append(grid)

    fp = template_fingerprint(
        source,
        [path.stem] if source == "image" else [g.name for g in grids],
        tables_2d,
        use_header_text=(source != "image"),
    )
    cached_map = load_template_mapping(settings.table_cache_dir, fp) or {}
    tables = _pass(tables_2d, used, path.name, cached_map or None)
    result = ParseResult(
        path=str(path), source=source, template_fp=fp, tables=tables,
        sheets=[g.name for g in grids], template_hit=bool(cached_map),
    )
    result.texts = textify(tables, path.name)
    return result
