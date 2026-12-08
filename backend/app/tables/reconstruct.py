"""表格还原：合并单元格填充 → 多级表头扁平化 → 特殊行识别 → 透视转二维。

全部是确定性代码，不调模型。理由：这几步的输入输出都是结构化的（格子的坐标和值），
模型在这里只会引入随机性；模型该上场的地方是「这一列到底是不是目的港」这种语义歧义。
"""

from __future__ import annotations

import re

from .model import Cell, ColumnHeader, SheetGrid, Table2D

TOTAL_RE = re.compile(r"^\s*(合\s*计|总\s*计|小\s*计|total|subtotal|sum)\s*[:：]?\s*$", re.IGNORECASE)
NOTE_RE = re.compile(r"^\s*(备\s*注|注\s*[:：]|说\s*明|notes?|remark)", re.IGNORECASE)
NUMBER_RE = re.compile(r"^-?[\d,]+(?:\.\d+)?$")
DATE_RE = re.compile(r"^\d{4}[-/年]\d{1,2}([-/月]\d{1,2}日?)?(~|至|-|—)\d{4}[-/年]\d{1,2}.*$|^\d{4}-\d{2}-\d{2}$")

# 单位行：表头下面经常跟一行「USD / CBM / RT」或「（单位）」，它不是数据
UNIT_TOKENS = {
    "usd", "cny", "rmb", "eur", "hkd", "元", "美元", "人民币",
    "cbm", "rt", "吨", "kg", "柜", "票", "单位", "（单位）", "(单位)", "币种",
}


def _is_number(value) -> bool:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return True
    if isinstance(value, str):
        return bool(NUMBER_RE.match(value.strip()))
    return False


def _is_date_like(value) -> bool:
    return isinstance(value, str) and bool(DATE_RE.match(value.strip()))


def fill_merges(grid: SheetGrid) -> SheetGrid:
    """把合并区域的值填到区域内的每个格子（保留 merged_from 指回源格）。

    为什么必须填：合并表头里「箱型价格（USD）」只写在左上角那一格，其余格是空的。
    不填的话，后面按列取表头会看到一堆空列名，列角色就判不了。
    """
    for (r1, c1, r2, c2) in grid.merges:
        src = grid.cell(r1, c1)
        if src is None:
            continue
        for r in range(r1, r2 + 1):
            for c in range(c1, c2 + 1):
                if (r, c) == (r1, c1):
                    continue
                target = grid.cell(r, c)
                cell = Cell(
                    value=src.value,
                    row=r,
                    col=c,
                    coord=target.coord if target else f"R{r}C{c}",
                    merged_from=src.coord,
                )
                if target is None:
                    _ensure(grid, r, c)
                    grid.rows[r - 1][c - 1] = cell
                else:
                    target.value = src.value
                    target.merged_from = src.coord
    return grid


def _ensure(grid: SheetGrid, row: int, col: int) -> None:
    while len(grid.rows) < row:
        grid.rows.append([])
    line = grid.rows[row - 1]
    while len(line) < col:
        line.append(None)


def _primary_values(grid: SheetGrid, r: int) -> list:
    """一行里「自己就是源格」的值（合并区域只算一次）。

    合并填充后，A1 的标题会被复制到 B1..E1，如果直接数非空格会以为
    「这一行有 5 个格」——标题行和跨列表头就都识别不出来了。
    """
    out = []
    for c in range(1, grid.max_col + 1):
        cell = grid.cell(r, c)
        if cell is None or cell.value is None or cell.merged_from:
            continue
        if str(cell.value).strip():
            out.append(cell.value)
    return out


def find_title_rows(grid: SheetGrid) -> set[int]:
    """找出「跨整行的大标题行」。

    标题必须排除在表头之外：它只有一个格子且横跨全表，如果不排除，
    首列的表头会变成「货代报价单（含附加费）/航线」这种把标题当父级的长名字。
    """
    titles: set[int] = set()
    for r in range(1, min(grid.max_row, 5) + 1):
        values = _primary_values(grid, r)
        if len(values) != 1:
            continue
        width = 1
        for (r1, c1, r2, c2) in grid.merges:
            if r1 <= r <= r2:
                width = max(width, c2 - c1 + 1)
        if width >= max(3, grid.max_col * 0.6):
            titles.add(r)
    return titles


def _is_unit_row(values: list) -> bool:
    """「USD / CBM / 元」这类单位行：不是数据，也不应算作语义表头。"""
    texts = [str(v).strip().lower() for v in values if v is not None and str(v).strip()]
    if not texts:
        return False
    return sum(1 for t in texts if t in UNIT_TOKENS) >= max(1, len(texts) // 2)


def detect_header_rows(grid: SheetGrid, max_scan: int = 8) -> int:
    """猜表头占几行。

    判据：从顶部往下，连续「非空格 >= 2 且数字占比 < 0.3」的行算表头；
    遇第一行「数字/日期占比高」或「只有 1 个非空格」就停（后者通常是标题行之后的数据首行）。
    跨整行的大标题行既不算表头也不算停止信号，直接跳过。
    """
    titles = find_title_rows(grid)
    header_rows = 0
    for r in range(1, min(grid.max_row, max_scan) + 1):
        if r in titles:
            continue
        values = _primary_values(grid, r)
        non_empty = [v for v in values if str(v).strip()]
        if len(non_empty) <= 1:
            # 空行 / 行内只有一个值：表头还没开始，继续往下看
            continue
        if _is_unit_row(values):
            # 单位行（USD / CBM / （单位））不属于表头语义，也不应终止表头区
            continue
        numeric = sum(1 for v in non_empty if _is_number(v))
        dated = sum(1 for v in non_empty if _is_date_like(v))
        if numeric + dated >= max(2, len(non_empty) * 0.3):
            break
        header_rows = r
    return header_rows

def flatten_header(grid: SheetGrid, header_rows: int) -> list[ColumnHeader]:
    """把多级表头压成一列一个名字，并保留各级坐标。

    "箱型价格（USD）/20GP" 这种名字对模型友好（保留父级语义），
    但列角色匹配用 leaf（20GP），否则 20GP/40GP 会互相干扰。
    """
    headers: list[ColumnHeader] = []
    titles = find_title_rows(grid)

    for c in range(1, grid.max_col + 1):
        parents: list[str] = []
        leaf = ""
        coords: list[str] = []
        for r in range(1, header_rows + 1):
            if r in titles:
                continue
            cell = grid.cell(r, c)
            if cell is None or cell.value is None:
                continue
            text = str(cell.value).strip()
            if not text:
                continue
            coords.append(cell.coord)
            if r == header_rows and len(text) <= 40 and text.strip().lower() not in UNIT_TOKENS:
                leaf = text
            else:
                parents.append(text)
        if not leaf and parents:
            leaf = parents.pop()
            # 最后一级是单位行（USD / CBM）时继续往上取，否则列名会变成 "USD"
            while leaf.strip().lower() in UNIT_TOKENS and parents:
                leaf = parents.pop()
        if not leaf:
            continue
        # 父级去重并去掉与 leaf 相同的项
        uniq: list[str] = []
        for p in parents:
            if p and p != leaf and p not in uniq:
                uniq.append(p)
        headers.append(ColumnHeader(col=c, leaf=leaf, parents=uniq, coords=coords))
    return headers


def classify_rows(grid: SheetGrid, header_rows: int) -> tuple[list, list, list]:
    """把表头以下的行分成 数据行 / 合计行 / 备注行。"""
    data, totals, notes = [], [], []
    for r in range(header_rows + 1, grid.max_row + 1):
        cells = [grid.cell(r, c) for c in range(1, grid.max_col + 1)]
        values = [c.value if c else None for c in cells]
        non_empty = [v for v in values if v is not None and str(v).strip()]
        if not non_empty:
            continue
        first_text = str(non_empty[0]).strip()
        joined = " ".join(str(v).strip() for v in non_empty)
        if TOTAL_RE.match(first_text):
            totals.append(cells)
            continue
        if NOTE_RE.match(first_text) or (len(non_empty) == 1 and len(joined) > 12):
            notes.append(cells)
            continue
        if _is_unit_row(values):
            # 表头下的单位行：既不进数据也不进备注，直接丢弃
            continue
        data.append(cells)
    return data, totals, notes


# ── 透视转二维 ────────────────────────────────────────────────────────
BOX_LABEL_RE = re.compile(r"^(20|40|45)\s*(GP|HQ|HC|RF|OT|FR|'|\")$", re.IGNORECASE)


def looks_like_box(label: str) -> bool:
    return bool(BOX_LABEL_RE.match(label.strip()))


def melt_pivot(
    headers: list[ColumnHeader], data: list[list[Cell | None]]
) -> tuple[list[ColumnHeader], list[list[Cell | None]]]:
    """把「一列箱型 + 一列价格」的长表转成「每个箱型一列」的宽表。

    只在同时满足两个条件时动手：
      1. 有一列的表头看起来是箱型维度（箱型/柜型/size/type）；
      2. 有一列看起来是价格（价格/运价/单价/price/amount）。
    否则原样返回 —— 已经是宽表（20GP/40GP 各占一列）的情况不该被动。
    """
    dim_col = None
    price_col = None
    for h in headers:
        leaf = h.leaf.lower()
        if dim_col is None and (looks_like_box(leaf) is False and
                                any(k in leaf for k in ("箱型", "柜型", "箱类", "containertype", "size", "type"))):
            dim_col = h.col
        if price_col is None and any(k in leaf for k in ("价格", "运价", "单价", "金额", "price", "amount", "rate")):
            price_col = h.col
    if dim_col is None or price_col is None:
        return headers, data

    by_col = {h.col: h for h in headers}
    base_headers = [h for h in headers if h.col not in (dim_col, price_col)]
    box_names: list[str] = []
    grouped: dict[tuple, dict[str, Cell | None]] = {}

    # 除维度/价格列之外，还可能存在「附加费 / 里程」这类数值度量。
    # 它们不能进分组 key（否则同一航线会被拆成多行），只取首行的值带出去。
    measure_cols: set[int] = set()
    for h in base_headers:
        col_values = [
            row[h.col - 1].value
            for row in data
            if len(row) >= h.col and row[h.col - 1] is not None
        ]
        if col_values and all(_is_number(v) for v in col_values):
            measure_cols.add(h.col)
    key_headers = [h for h in base_headers if h.col not in measure_cols]
    measures: dict[tuple, dict[int, Cell | None]] = {}

    for row in data:
        dim_cell = row[dim_col - 1] if len(row) >= dim_col else None
        price_cell = row[price_col - 1] if len(row) >= price_col else None
        if dim_cell is None or price_cell is None:
            continue
        box = str(dim_cell.value).strip().upper().replace("'", "GP").replace('"', "GP")
        if box not in box_names:
            box_names.append(box)
        key = tuple(
            (row[h.col - 1].value if len(row) >= h.col and row[h.col - 1] else None)
            for h in key_headers
        )
        grouped.setdefault(key, {})[box] = price_cell
        if key not in measures:
            measures[key] = {
                h.col: (row[h.col - 1] if len(row) >= h.col else None) for h in base_headers
                if h.col in measure_cols
            }

    if not grouped:
        return headers, data

    # 重排后的列号必须重编：原表头带着旧 col 下标，拼接后会和实际列错位
    # （踩过：纵向合并长表转宽后，carrier 拿到了价格值）
    new_headers: list[ColumnHeader] = []
    for i, h in enumerate(base_headers, start=1):
        new_headers.append(ColumnHeader(col=i, leaf=h.leaf, parents=h.parents, coords=h.coords))
    for k, box in enumerate(box_names):
        new_headers.append(
            ColumnHeader(
                col=len(base_headers) + k + 1,
                leaf=box,
                parents=[by_col[price_col].leaf] if by_col.get(price_col) else [],
                coords=[],
            )
        )

    new_rows: list[list[Cell | None]] = []
    for key, boxes in grouped.items():
        line: list[Cell | None] = []
        measured = measures.get(key, {})
        for h in base_headers:
            if h.col in measure_cols:
                line.append(measured.get(h.col))
                continue
            idx = next((i for i, kh in enumerate(key_headers) if kh.col == h.col), None)
            value = key[idx] if idx is not None else None
            line.append(Cell(value=value, row=0, col=0, coord="") if value is not None else None)
        for box in box_names:
            line.append(boxes.get(box))
        new_rows.append(line)
    return new_headers, new_rows


def build_table(grid: SheetGrid) -> Table2D:
    """一张 sheet → Table2D（不做语义映射）。"""
    fill_merges(grid)
    header_rows = detect_header_rows(grid)
    headers = flatten_header(grid, header_rows) if header_rows else []
    data, totals, notes = classify_rows(grid, header_rows)
    if headers:
        headers, data = melt_pivot(headers, data)
    return Table2D(
        sheet=grid.name,
        source=grid.source,
        header_rows=header_rows,
        headers=headers,
        data_rows=data,
        total_rows=totals,
        note_rows=notes,
        page=grid.page,
    )
