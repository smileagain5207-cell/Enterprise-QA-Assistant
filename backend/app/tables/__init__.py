"""表格结构化解析（运价文件优先）。

与 `rag/` 的分工：
    `rag/`   解决「这段文字能不能被找到」——文档级检索；
    `tables/` 解决「这个价格到底是哪一格、能不能被机器算」——单元格级结构化。

两边的产物互相指回：结构化结果里的 provenance 指向原单元格，
同时会 textify 成自然语言写进 chunks，让问答侧不改代码就能用上。
"""

from __future__ import annotations

from .model import Cell, ColumnHeader, SheetGrid, Table2D
from .roles import detect_currency, map_columns, normalize_box
from .schema import Issue, RateRecord, RateTable, Surcharge
from .service import ParseResult, parse_rate_file

__all__ = [
    "Cell",
    "ColumnHeader",
    "SheetGrid",
    "Table2D",
    "Issue",
    "RateRecord",
    "RateTable",
    "Surcharge",
    "ParseResult",
    "parse_rate_file",
    "map_columns",
    "normalize_box",
    "detect_currency",
]
