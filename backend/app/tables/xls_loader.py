"""旧版 .xls 通道（Excel 97-2003）。

现实情况：船司/货代很多还在发 .xls。openpyxl 读不了，必须用 xlrd。
但 xlrd 只能拿到值，拿不到合并单元格拓扑与公式 —— 所以这条通道的
还原质量天然低于 xlsx，要把这个差异明确告诉上层（issues 里记 warn）。
"""

from __future__ import annotations

import logging
from pathlib import Path

from .model import Cell, SheetGrid

log = logging.getLogger(__name__)


def load_xls(path: str | Path) -> list[SheetGrid]:
    try:
        import xlrd
    except ImportError as exc:  # pragma: no cover - 依赖缺失路径
        raise RuntimeError("读取 .xls 需要安装 xlrd（pip install xlrd）") from exc

    path = Path(path)
    book = xlrd.open_workbook(str(path), formatting_info=True)
    grids: list[SheetGrid] = []

    for sheet in book.sheets():
        rows: list[list[Cell | None]] = []
        for r in range(sheet.nrows):
            line: list[Cell | None] = []
            for c in range(sheet.ncols):
                value = sheet.cell_value(r, c)
                if value is None or (isinstance(value, str) and not value.strip()):
                    line.append(None)
                    continue
                line.append(Cell(value=value, row=r + 1, col=c + 1, coord=f"{_col(c + 1)}{r + 1}"))
            rows.append(line)

        merges: list[tuple[int, int, int, int]] = []
        for (r1, r2, c1, c2) in getattr(sheet, "merged_cells", []) or []:
            if r2 - r1 >= 0 and c2 - c1 >= 0:
                merges.append((r1 + 1, c1 + 1, r2, c2 + 1))

        grids.append(SheetGrid(name=sheet.name, rows=rows, merges=merges, source="xls"))

    log.info("xls 读取完成 %s：%d 个 sheet（无合并拓扑时将由空值推断）", path.name, len(grids))
    return grids


def _col(index: int) -> str:
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters
