"""xlsx/xls 读取：保留合并单元格拓扑、公式原文与缓存值。

三个都读到的原因：
  * 合并拓扑 —— 决定「多级表头怎么拼」「合并单元格的空白该填什么」；
  * 公式原文  —— 加上缓存值才能做勾稽（公式算出来的 ≠ 表里写的，就说明表被改过）；
  * 坐标      —— 每个最终字段都要能点回原单元格，这是与「文档级 RAG」的核心区别。
"""

from __future__ import annotations

import logging
import re
from pathlib import Path

from .model import Cell, SheetGrid

log = logging.getLogger(__name__)

_SUM_RE = re.compile(r"SUM\(\s*\$?([A-Z]{1,2})\$?(\d+)\s*:\s*\$?([A-Z]{1,2})\$?(\d+)\s*\)", re.IGNORECASE)
_REF_RE = re.compile(r"\$?([A-Z]{1,2})\$?(\d+)")


def _recompute(formula: str, rows: list[list[Cell | None]]) -> float | None:
    """重算简单公式（缓存值缺失时用）。

    为什么需要：Excel 由程序导出、或从未被 Excel 打开过时，公式格的缓存值是空的。
    实测：openpyxl 写出的文件里 `=SUM(D4:D6)` 的 cached 就是 None，合计行会整行变空，
    校验层直接报「合计对不上」。只支持 SUM 区间与四则运算，其余公式返回 None 交给人工。
    """
    from openpyxl.utils import column_index_from_string

    def lookup(col_letter: str, row: int) -> float | None:
        ci = column_index_from_string(col_letter.upper())
        if row < 1 or row > len(rows):
            return None
        line = rows[row - 1]
        cell = line[ci - 1] if ci <= len(line) else None
        if cell is None:
            return 0.0
        val = cell.cached if cell.formula else cell.value
        try:
            return float(val) if val is not None else 0.0
        except (TypeError, ValueError):
            return None

    def sum_repl(m: re.Match) -> str:
        c1, r1, c2, r2 = m.group(1).upper(), int(m.group(2)), m.group(3).upper(), int(m.group(4))
        if c1 != c2:
            raise ValueError("暂不支持跨列求和")
        total = 0.0
        for r in range(r1, r2 + 1):
            v = lookup(c1, r)
            if v is None:
                raise ValueError("区间内含非数值")
            total += v
        return repr(total)

    expr = formula.lstrip("=")
    try:
        expr = _SUM_RE.sub(sum_repl, expr)
        if _REF_RE.search(expr):
            def ref_repl(m: re.Match) -> str:
                v = lookup(m.group(1), int(m.group(2)))
                if v is None:
                    raise ValueError("引用格非数值")
                return repr(v)

            expr = _REF_RE.sub(ref_repl, expr)
        from ..compute.expr import evaluate_expression

        return float(evaluate_expression(expr))
    except Exception:  # noqa: BLE001
        return None


def _coord(col: int, row: int) -> str:
    letters = ""
    c = col
    while c > 0:
        c, rem = divmod(c - 1, 26)
        letters = chr(65 + rem) + letters
    return f"{letters}{row}"


def load_xlsx(path: str | Path) -> list[SheetGrid]:
    from openpyxl import load_workbook
    from openpyxl.utils import get_column_letter

    path = Path(path)
    # data_only=False 拿公式；data_only=True 拿 Excel 保存时缓存的计算结果
    wb_formula = load_workbook(str(path), data_only=False, read_only=False)
    wb_cached = load_workbook(str(path), data_only=True, read_only=False)

    grids: list[SheetGrid] = []
    for ws in wb_formula.worksheets:
        ws_cached = wb_cached[ws.title]
        rows: list[list[Cell | None]] = []
        for r in range(1, ws.max_row + 1):
            line: list[Cell | None] = []
            for c in range(1, ws.max_column + 1):
                src = ws.cell(row=r, column=c)
                raw = src.value
                if raw is None or (isinstance(raw, str) and not raw.strip()):
                    line.append(None)
                    continue
                formula = raw if isinstance(raw, str) and raw.startswith("=") else None
                cell = Cell(
                    value=raw,
                    row=r,
                    col=c,
                    coord=f"{get_column_letter(c)}{r}",
                    formula=formula,
                )
                if formula:
                    cached = ws_cached.cell(row=r, column=c).value
                    cell.cached = cached
                    # 公式格的「值」以缓存值为准；缓存丢了就留 None，交给校验层报出来
                    cell.value = cached
                line.append(cell)
            rows.append(line)

        merges = [
            (m.min_row, m.min_col, m.max_row, m.max_col) for m in ws.merged_cells.ranges
        ]
        # 缓存值缺失的公式 → 自己重算（只支持 SUM / 四则），并在 cell 上标记
        for line in rows:
            for cell in line:
                if cell is None or not cell.formula or cell.value is not None:
                    continue
                value = _recompute(cell.formula, rows)
                if value is not None:
                    cell.cached = value
                    cell.value = value
                    cell.recomputed = True
        grids.append(SheetGrid(name=ws.title, rows=rows, merges=merges, source="xlsx"))

    wb_formula.close()
    wb_cached.close()
    log.debug("xlsx 读取完成 %s：%d 个 sheet", path.name, len(grids))
    return grids
