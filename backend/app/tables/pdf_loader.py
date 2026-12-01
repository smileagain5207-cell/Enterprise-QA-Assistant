"""PDF 表格通道：pdfplumber 抽「有表格线/有文本层」的表格。

为什么不是 PyMuPDF 的 get_text：那只有纯文本，没有单元格边界，
合并单元格和跨页表就无从还原。pdfplumber 能给出每格的 bbox，溯源才做得到。

已知边界（写在代码里，免得后来人以为万能）：
  * 无表格线的「空白对齐表」抽不稳，需要靠 VLM 通道；
  * 扫描件没有文本层，extract_tables 会返回空 → 必须走图片通道。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .model import Cell, SheetGrid

log = logging.getLogger(__name__)


def load_pdf(path: str | Path) -> list[SheetGrid]:
    import pdfplumber

    path = Path(path)
    grids: list[SheetGrid] = []
    with pdfplumber.open(str(path)) as pdf:
        for page_no, page in enumerate(pdf.pages, start=1):
            tables = page.extract_tables() or []
            for t_idx, table in enumerate(tables, start=1):
                rows: list[list[Cell | None]] = []
                for r, raw_row in enumerate(table, start=1):
                    line: list[Cell | None] = []
                    for c, value in enumerate(raw_row, start=1):
                        text = (value or "").strip()
                        if not text:
                            line.append(None)
                            continue
                        line.append(Cell(value=text, row=r, col=c, coord=f"p{page_no}:r{r}c{c}"))
                    rows.append(line)
                if not any(any(c is not None for c in line) for line in rows):
                    continue
                grids.append(
                    SheetGrid(
                        name=f"第{page_no}页表{t_idx}",
                        rows=rows,
                        merges=[],          # PDF 拿不到合并拓扑，靠空值推断
                        source="pdf",
                        page=page_no,
                    )
                )
            if not tables:
                log.info("PDF 第 %d 页没有识别到表格（可能是扫描件或空白对齐）", page_no)
    return grids
