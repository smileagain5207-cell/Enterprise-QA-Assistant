"""结构化解析的入口：选通道 → 还原表格 → 组装运价条目 → 出指标。

对外只暴露 `parse_rate_file()`，返回的东西同时服务三个用途：
  1. 存库（doc_tables / doc_rows，供 SQL 聚合与导出 JSON）；
  2. 文本化（写进现有 chunks，让问答侧立刻能回答运价问题）；
  3. 评测（issues / metrics，回放脚本按它算准确率与人工复核率）。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from .build import build_records, template_fingerprint, textify
from .model import SheetGrid, Table2D
from .pdf_loader import load_pdf
from .reconstruct import build_table
from .schema import RateTable
from .xlsx_loader import load_xlsx

log = logging.getLogger(__name__)

SUPPORTED = {".xlsx", ".xlsm", ".pdf"}


@dataclass
class ParseResult:
    path: str
    source: str
    template_fp: str
    tables: list[RateTable] = field(default_factory=list)
    texts: list[str] = field(default_factory=list)
    sheets: list[str] = field(default_factory=list)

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


def _load(path: Path) -> list[SheetGrid]:
    suffix = path.suffix.lower()
    if suffix in (".xlsx", ".xlsm"):
        return load_xlsx(path)
    if suffix == ".pdf":
        return load_pdf(path)
    raise ValueError(f"不支持的格式：{suffix}（当前支持 {sorted(SUPPORTED)}）")


def parse_rate_file(path: str | Path) -> ParseResult:
    path = Path(path)
    grids = _load(path)
    source = grids[0].source if grids else "unknown"

    tables_2d: list[Table2D] = []
    rate_tables: list[RateTable] = []
    for grid in grids:
        table = build_table(grid)
        if not table.headers or not table.data_rows:
            log.info("%s / %s：没有数据行，跳过", path.name, grid.name)
            continue
        tables_2d.append(table)
        rate_tables.append(build_records(table, grid, doc_name=path.name))

    fp = template_fingerprint(source, [g.name for g in grids], tables_2d)
    for t in rate_tables:
        t.template_fp = fp

    result = ParseResult(
        path=str(path),
        source=source,
        template_fp=fp,
        tables=rate_tables,
        sheets=[g.name for g in grids],
    )
    result.texts = textify(rate_tables, path.name)
    return result
