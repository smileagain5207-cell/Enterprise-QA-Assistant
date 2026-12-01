"""模板指纹与运价表 → 标准条目的组装。

模板指纹的作用：同一份模板（同样的表头、同样的合并拓扑）下次可以直接复用
已经确认过的映射规则，既不重复调模型，也能立刻发现「模板改版了」。
"""

from __future__ import annotations

import hashlib
import json

from .knowledge import match_carrier, normalize_port
from .model import SheetGrid, Table2D
from .roles import detect_currency, map_columns, normalize_box
from .rules import compile_rules
from .schema import (
    Issue,
    RateRecord,
    RateTable,
    check_formulas,
    parse_date,
    split_validity,
    to_float,
    validate_records,
)


def template_fingerprint(
    source: str,
    sheet_names: list[str],
    tables: list[Table2D],
    *,
    use_header_text: bool = True,
) -> str:
    """把「版式特征」压成一个短 hash。

    参与哈希的都是版式属性（表头文字、层级、合并拓扑），不含价格数值——
    否则每换一版价格就变指纹，模板就永远命中不了。

    use_header_text=False 用于图片/扫描件通道：视觉模型每次回的表头文字
    可能差一个字（“箱型价格” vs “箱型价格（USD）”），拿文字做指纹会永远不命中；
    这类通道改用「表头行数 + 列数」这俩稳定特征。
    """
    feature = {
        "source": source,
        "sheets": sorted(sheet_names),
        "tables": [
            {
                "header_rows": t.header_rows,
                "n_columns": len(t.headers),
                **({"headers": [h.label for h in t.headers]} if use_header_text else {}),
            }
            for t in tables
        ],
    }
    blob = json.dumps(feature, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha1(blob).hexdigest()[:12]


def _merged_text(table: Table2D) -> str:
    parts = [h.label for h in table.headers]
    for row in table.note_rows:
        for cell in row:
            if cell and cell.value:
                parts.append(str(cell.value))
    return " ".join(parts)


def build_records(
    table: Table2D,
    grid: SheetGrid,
    doc_name: str = "",
    extra_roles: dict[str, str] | None = None,
) -> RateTable:
    """一张 Table2D → 运价条目（带 provenance 与校验问题）。

    extra_roles: 「列名 → 角色」的外部裁定（模板缓存或模型裁决），
        只用于规则没认出来的列，不覆盖规则已经给定的结果。
    """
    roles, boxes, unresolved = map_columns(table.headers)
    header_by_col = table.header_by_col()

    # 把外部裁定的角色补进映射（box:XX 进 boxes，其余进 roles）
    applied: list[str] = []
    if extra_roles:
        for h in list(unresolved):
            role = extra_roles.get(h.label)
            if not role:
                continue
            if role.startswith("box:"):
                box = normalize_box(role.split(":", 1)[1])
                if box:
                    boxes.setdefault(box, h.col)
                    applied.append(h.label)
                    unresolved.remove(h)
            elif role in ("origin", "dest", "carrier", "route", "currency",
                          "valid_from", "valid_to", "validity", "price"):
                roles.setdefault(role, h.col)
                applied.append(h.label)
                unresolved.remove(h)
    col_text = _merged_text(table)
    currency = detect_currency(col_text) or "USD"

    issues: list[Issue] = []
    for h in unresolved:
        issues.append(Issue(level="warn", code="column_unmapped",
                            message=f"列「{h.label}」没有匹配到任何字段，已忽略",
                            cell=h.coords[0] if h.coords else None))

    # 船司可能根本不在表里：写在标题/文件名/sheet 名里（“COSCO 美线运价”）
    title_text = " ".join(
        str(grid.value(r, c)).strip()
        for r in range(1, min(grid.max_row, 3) + 1)
        for c in range(1, grid.max_col + 1)
        if grid.value(r, c) is not None
    )[:200]
    table_carrier = match_carrier(title_text, table.sheet, doc_name)

    records: list[RateRecord] = []
    for row in table.data_rows:
        def val(col: int | None, _row=row):
            if not col or len(_row) < col:
                return None
            return _row[col - 1]

        prov: dict[str, str] = {}
        rec = RateRecord(currency=currency, source_sheet=table.sheet, source_page=table.page)

        for role, attr in (("origin", "origin"), ("dest", "dest"), ("route", "route"),
                           ("carrier", "carrier")):
            cell = val(roles.get(role))
            if cell is not None and cell.value not in (None, ""):
                setattr(rec, attr, str(cell.value).strip())
                prov[attr] = cell.coord
        if not rec.carrier and table_carrier:
            rec.carrier = table_carrier
        if rec.origin:
            rec.origin = normalize_port(rec.origin) or rec.origin
        if rec.dest:
            rec.dest = normalize_port(rec.dest) or rec.dest

        if "valid_from" in roles or "valid_to" in roles:
            c1, c2 = val(roles.get("valid_from")), val(roles.get("valid_to"))
            rec.valid_from = parse_date(c1.value) if c1 else None
            rec.valid_to = parse_date(c2.value) if c2 else None
            if c1 and rec.valid_from:
                prov["valid_from"] = c1.coord
            if c2 and rec.valid_to:
                prov["valid_to"] = c2.coord

        if "validity" in roles:
            cell = val(roles["validity"])
            if cell is not None and cell.value:
                f, t = split_validity(cell.value)
                rec.valid_from = rec.valid_from or f
                rec.valid_to = rec.valid_to or t
                if f or t:
                    prov["valid_from"] = cell.coord

        for box, col in boxes.items():
            cell = val(col)
            price = to_float(cell.value) if cell else None
            if price is not None:
                rec.box_prices[box] = price
                prov[f"box_prices.{box}"] = cell.coord

        # 单一「价格」列（长表 / 透视）→ 记在 price 上，交给 melt 后的列名兜底
        if not rec.box_prices and "price" in roles:
            cell = val(roles["price"])
            price = to_float(cell.value) if cell else None
            if price is not None:
                rec.box_prices["20GP"] = price
                prov["box_prices.20GP"] = cell.coord

        if not rec.box_prices and not (rec.origin or rec.dest or rec.route):
            continue  # 表尾杂行

        rec.provenance = prov
        records.append(rec)

    # 合计行 → {箱型: 值}，并带上坐标
    totals: dict[str, float] = {}
    for row in table.total_rows:
        for box, col in boxes.items():
            if len(row) >= col:
                cell = row[col - 1]
                price = to_float(cell.value) if cell else None
                if price is not None:
                    totals[box] = price

    remarks: list[str] = []
    for row in table.note_rows:
        text = " ".join(str(c.value) for c in row if c and c.value)
        if text.strip():
            remarks.append(text.strip())
    rules = compile_rules(remarks)
    for rec in records:
        rec.remarks = remarks
        rec.rules = rules

    issues.extend(validate_records(records, totals))
    check_formulas(grid, issues)

    for rec in records:
        if not rec.provenance:
            rec.confidence = 0.3
        elif len(rec.box_prices) < len(boxes):
            rec.confidence = 0.7
        else:
            rec.confidence = 0.95

    for rec in records:
        if rec.surcharges:
            rec.confidence = min(rec.confidence, 0.9)
    return RateTable(
        sheet=table.sheet,
        template_fp="",              # 由 service 统一回填（需要跨 sheet 信息）
        header_rows=table.header_rows,
        source=table.source,
        columns={**( {r: header_by_col[c].label for r, c in roles.items() if c in header_by_col} ),
                 **({f"box:{b}": header_by_col[c].label for b, c in boxes.items() if c in header_by_col})},
        records=records,
        totals=totals,
        issues=issues,
        skipped_rows=len(table.note_rows) + len(table.total_rows),
        applied_roles=applied,
    )


def textify(rate_tables: list[RateTable], doc_name: str) -> list[str]:
    """把结构化结果转成「规范句子」，供现有 RAG 检索入库。

    这样问答侧不用改：它查到的是人话（含价格与有效期），而聚合类问题
    可以直接走 SQL 查 doc_rows，两边数据同源。
    """
    out: list[str] = []
    for table in rate_tables:
        if not table.records:
            continue
        head = f"【运价表】{doc_name} · 工作表「{table.sheet}」" if doc_name else f"【运价表】{table.sheet}"
        lines = [head]
        for rec in table.records:
            route = rec.route or " → ".join(x for x in (rec.origin, rec.dest) if x)
            prices = "，".join(f"{box} {price:g}" for box, price in sorted(rec.box_prices.items()))
            validity = ""
            if rec.valid_from or rec.valid_to:
                validity = f"，有效期 {rec.valid_from or '不限'} 至 {rec.valid_to or '不限'}"
            carrier = f"，船司 {rec.carrier}" if rec.carrier else ""
            lines.append(f"{route}{carrier}：{prices} {rec.currency}{validity}")
        if table.totals:
            # 必须标清楚这是「本文件」的合计：否则模型会把单份文件的合计
            # 当成全库合计（实测问“所有运价表 20GP 合计”，它回了 5460 而不是 10920）
            scope = f"（仅 {doc_name} 这一份文件）" if doc_name else "（仅本文件）"
            lines.append(
                f"本文件合计{scope}：" + "，".join(f"{b} {v:g}" for b, v in sorted(table.totals.items()))
            )
        if table.records and table.records[0].remarks:
            lines.append("备注：" + "；".join(table.records[0].remarks))
        out.append("\n".join(lines))
    return out
