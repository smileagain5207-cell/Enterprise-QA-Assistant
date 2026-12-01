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


def _row_signature(grid: SheetGrid, row_idx: int = 1) -> tuple[str, ...]:
    if row_idx > grid.max_row:
        return ()
    line = grid.rows[row_idx - 1]
    return tuple(str(c.value).strip() if c and c.value else "" for c in line)


def stitch_pages(grids: list[SheetGrid]) -> list[SheetGrid]:
    """跳页表格拼接：下一页重复了表头就把它当成同一张表。

    真实运价单经常一页装不下，导成 PDF 后每页都重复表头。
    不拼的话，后面几页的数据行没有列名，只能归到「unnamed」列里。

    判据保守：只有「下一张表的首行与上一张表首行完全一致」才拼，
    否那么宁可当两张表（错拼比不拼更难发现）。
    """
    if not grids:
        return grids

    stitched: list[SheetGrid] = [grids[0]]
    for grid in grids[1:]:
        prev = stitched[-1]
        if _row_signature(prev, 1) and _row_signature(prev, 1) == _row_signature(grid, 1):
            base = prev.max_row
            for offset, line in enumerate(grid.rows[1:], start=1):
                new_line: list[Cell | None] = []
                for c, cell in enumerate(line, start=1):
                    if cell is None:
                        new_line.append(None)
                        continue
                    new_line.append(
                        Cell(
                            value=cell.value,
                            row=base + offset,
                            col=c,
                            coord=f"p{grid.page}:r{cell.row}c{c}",
                        )
                    )
                prev.rows.append(new_line)
            prev.name = f"{prev.name}+{grid.name}"
            log.info("跨页表格已拼接：%s（+%d 行）", prev.name, grid.max_row - 1)
            continue
        stitched.append(grid)
    return stitched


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
    return stitch_pages(grids)
