"""表格的中间表示：单元格、工作表网格、二维表。

为什么要自己定义一层，而不直接拿 openpyxl 的 worksheet 到处传：
    xlsx / pdf / 图片三条通道拿到的「原始形态」完全不同（一个是 cell 对象、
    一个是二维字符串数组、一个是模型吐的 JSON），但后面「合并填充 → 表头扁平化
    → 列角色 → 运价条目」的逻辑应该只有一份。所以先统一成这个结构。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Cell:
    """一个格子。coord 用于溯源，必须能精确指回原文件的一个位置。"""

    value: Any
    row: int          # 1-based
    col: int          # 1-based
    coord: str        # xlsx: "H7"；pdf: "p1:r4c8"；图片: "img:1:r4c8"
    formula: str | None = None   # xlsx 公式原文（=SUM(D4:D6)）
    cached: Any = None           # 公式的缓存值（Excel 保存时算好的那个）
    merged_from: str | None = None  # 该格是被合并区域填充来的 → 指回源格 coord
    recomputed: bool = False     # 缓存值缺失、由本系统重算得出

    @property
    def is_formula(self) -> bool:
        return bool(self.formula)


@dataclass
class SheetGrid:
    """一张工作表（或 PDF 的一页、图片里的一块）的网格。"""

    name: str
    rows: list[list[Cell | None]] = field(default_factory=list)
    # (min_row, min_col, max_row, max_col)，1-based，闭区间
    merges: list[tuple[int, int, int, int]] = field(default_factory=list)
    source: str = "xlsx"          # xlsx | pdf | image
    page: int | None = None

    @property
    def max_row(self) -> int:
        return len(self.rows)

    @property
    def max_col(self) -> int:
        return max((len(r) for r in self.rows), default=0)

    def cell(self, row: int, col: int) -> Cell | None:
        if row < 1 or row > len(self.rows):
            return None
        line = self.rows[row - 1]
        if col < 1 or col > len(line):
            return None
        return line[col - 1]

    def value(self, row: int, col: int) -> Any:
        c = self.cell(row, col)
        return c.value if c else None


@dataclass
class ColumnHeader:
    """一列的表头信息（多级表头已扁平化）。"""

    col: int
    leaf: str                 # 最贴近数据的那一级，如 "20GP"
    parents: list[str]        # 上面的各级，如 ["箱型价格（USD）"]
    coords: list[str]         # 参与拼装的单元格坐标（溯源用）

    @property
    def label(self) -> str:
        return "/".join([*self.parents, self.leaf]) if self.parents else self.leaf


@dataclass
class Table2D:
    """还原后的二维表：表头 + 数据行 + 各类特殊行。"""

    sheet: str
    source: str
    header_rows: int
    headers: list[ColumnHeader]
    data_rows: list[list[Cell | None]]
    total_rows: list[list[Cell | None]] = field(default_factory=list)
    note_rows: list[list[Cell | None]] = field(default_factory=list)
    page: int | None = None

    def header_by_col(self) -> dict[int, ColumnHeader]:
        return {h.col: h for h in self.headers}
