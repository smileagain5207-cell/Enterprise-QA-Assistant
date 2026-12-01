"""表格结构化解析的单元测试。

重点钉住几个「写的时候很容易想当然」的点：
  * 合并表头被复制到多列时，不能把标题当成父级（会变成超长列名）；
  * 程序导出的 xlsx 没有公式缓存值，必须自己重算，否则合计行整行变空；
  * 合计行与明细对不上时必须报 error（脏数据不许进价格库）；
  * 模板指纹只看版式，价格变了指纹不能变，否则模板永远命不中。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from app.tables import parse_rate_file
from app.tables.build import template_fingerprint
from app.tables.knowledge import match_carrier, normalize_port
from app.tables.reconstruct import build_table, detect_header_rows, fill_merges, find_title_rows
from app.tables.roles import map_columns, normalize_box
from app.tables.schema import RateRecord, parse_date, split_validity, validate_records
from app.tables.xlsx_loader import load_xlsx


def _make_xlsx(path: Path, *, total_formula: str = "=SUM(C4:C5)", wrong_total: bool = False) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws["A1"] = "MAERSK 2026 年 1 月运价"
    ws.merge_cells("A1:F1")
    ws["A2"] = "航线信息"
    ws.merge_cells("A2:B2")
    ws["C2"] = "箱型价格（USD）"
    ws.merge_cells("C2:D2")
    ws["E2"] = "有效期"
    ws["F2"] = "失效"
    for col, text in zip("ABCDEF", ["起运港", "目的港", "20GP", "40GP", "生效", "失效"], strict=True):
        ws[f"{col}3"] = text
    ws["A4"], ws["B4"], ws["C4"], ws["D4"] = "上海", "洛杉矶", 1850, 2300
    ws["E4"], ws["F4"] = "2026-01-01", "2026-01-31"
    ws["A5"], ws["B5"], ws["C5"], ws["D5"] = "宁波", "长滩", 1790, 2240
    ws["E5"], ws["F5"] = "2026-01-01", "2026-01-31"
    ws["A6"] = "合计"
    ws.merge_cells("A6:B6")
    ws["C6"] = total_formula
    ws["D6"] = 9999 if wrong_total else "=SUM(D4:D5)"
    ws["A7"] = "备注：危险品另加 300/柜"
    ws.merge_cells("A7:F7")
    wb.save(path)
    return path


def test_title_row_is_not_header(tmp_path: Path) -> None:
    """标题横跨整行时：既不算表头，也不能变成列名的父级。"""
    path = _make_xlsx(tmp_path / "a.xlsx")
    grid = load_xlsx(path)[0]
    fill_merges(grid)

    assert 1 in find_title_rows(grid)
    assert detect_header_rows(grid) == 3          # 第 2、3 行是表头，第 1 行是标题
    table = build_table(grid)
    origin = next(h for h in table.headers if h.leaf == "起运港")
    assert origin.parents == ["航线信息"]          # 不含标题
    assert "MAERSK" not in origin.label


def test_merged_header_flattens_with_parents(tmp_path: Path) -> None:
    path = _make_xlsx(tmp_path / "b.xlsx")
    grid = load_xlsx(path)[0]
    fill_merges(grid)
    table = build_table(grid)
    labels = {h.leaf: h.label for h in table.headers}
    assert labels["20GP"] == "箱型价格（USD）/20GP"
    assert labels["40GP"] == "箱型价格（USD）/40GP"


def test_formula_without_cached_value_is_recomputed(tmp_path: Path) -> None:
    """openpyxl 写出的文件没有缓存值（cached=None），必须自己算出来。"""
    path = _make_xlsx(tmp_path / "c.xlsx")
    grid = load_xlsx(path)[0]
    cell = grid.cell(6, 3)
    assert cell is not None and cell.is_formula
    assert cell.recomputed is True
    assert cell.value == 3640            # 1850 + 1790


def test_total_row_detected_and_check_passes(tmp_path: Path) -> None:
    path = _make_xlsx(tmp_path / "d.xlsx")
    result = parse_rate_file(path)
    table = result.tables[0]
    assert table.totals["20GP"] == 3640
    assert not result.needs_review

def test_total_mismatch_blocks(tmp_path: Path) -> None:
    """合计行写错 → error 级问题 → 需人工复核。"""
    path = _make_xlsx(tmp_path / "e.xlsx")
    from openpyxl import load_workbook

    wb = load_workbook(path)
    ws = wb["运价"]
    ws["C6"] = "=SUM(C4:C5)+100"
    wb.save(path)

    result = parse_rate_file(path)
    codes = {i.code for i in result.errors}
    assert "total_mismatch" in codes
    assert result.needs_review


def test_remarks_and_provenance(tmp_path: Path) -> None:
    path = _make_xlsx(tmp_path / "f.xlsx")
    result = parse_rate_file(path)
    rec = result.tables[0].records[0]
    assert rec.origin == "上海" and rec.dest == "洛杉矶"
    assert rec.box_prices == {"20GP": 1850, "40GP": 2300}
    assert rec.valid_from == "2026-01-01" and rec.valid_to == "2026-01-31"
    assert rec.carrier == "MAERSK"                    # 从标题里认出来的
    assert rec.provenance["box_prices.40GP"] == "D4"  # 能点回原单元格
    assert any("危险品" in r for r in rec.remarks)
    assert result.texts and "上海" in result.texts[0]


def test_template_fingerprint_ignores_prices(tmp_path: Path) -> None:
    a = _make_xlsx(tmp_path / "g1.xlsx")
    b = _make_xlsx(tmp_path / "g2.xlsx")
    from openpyxl import load_workbook

    wb = load_workbook(b)
    wb["运价"]["C4"] = 9999          # 只改价格
    wb.save(b)

    fp_a = parse_rate_file(a).template_fp
    fp_b = parse_rate_file(b).template_fp
    assert fp_a == fp_b

    wb = load_workbook(b)
    wb["运价"]["A3"] = "装货港"       # 改表头 → 版式变了
    wb.save(b)
    assert parse_rate_file(b).template_fp != fp_a


def test_roles_and_box_normalization() -> None:
    assert normalize_box("20'GP") == "20GP"
    assert normalize_box("40HQ") == "40HQ"
    assert normalize_box("40hc") == "40HQ"
    assert normalize_box("起运港") is None
    assert match_carrier("COSCO 美线运价") == "COSCO"
    assert match_carrier("马士基-2026年1月.xlsx") == "MAERSK"
    assert normalize_port("SHANGHAI") == "上海"
    assert normalize_port("洛杉矶") == "洛杉矶"


def test_map_columns_prefers_box_over_generic_price() -> None:
    from app.tables.model import ColumnHeader

    headers = [
        ColumnHeader(col=1, leaf="起运港", parents=[], coords=["A3"]),
        ColumnHeader(col=2, leaf="20GP", parents=["箱型价格（USD）"], coords=["B2", "B3"]),
        ColumnHeader(col=3, leaf="总价20GP", parents=[], coords=["C3"]),
    ]
    roles, boxes, unresolved = map_columns(headers)
    assert roles["origin"] == 1
    assert boxes == {"20GP": 2}
    assert [h.leaf for h in unresolved] == ["总价20GP"]


def test_validate_catches_range_and_reversed_validity() -> None:
    rec = RateRecord(origin="上海", dest="洛杉矶", box_prices={"20GP": 999999},
                     valid_from="2026-02-01", valid_to="2026-01-01")
    issues = validate_records([rec], {})
    codes = {i.code for i in issues}
    assert "price_out_of_range" in codes
    assert "validity_reversed" in codes


def test_date_helpers() -> None:
    assert parse_date("2026/1/5") == "2026-01-05"
    assert parse_date("2026年1月5日") == "2026-01-05"
    assert split_validity("2026-03-01~2026-03-31") == ("2026-03-01", "2026-03-31")
    assert split_validity("2026-03-01 至 2026-03-31") == ("2026-03-01", "2026-03-31")


def test_fingerprint_is_stable_for_same_layout(tmp_path: Path) -> None:
    path = _make_xlsx(tmp_path / "h.xlsx")
    grid = load_xlsx(path)[0]
    table = build_table(grid)
    fp1 = template_fingerprint("xlsx", ["运价"], [table])
    fp2 = template_fingerprint("xlsx", ["运价"], [table])
    assert fp1 == fp2 and len(fp1) == 12


@pytest.mark.parametrize("text,expected", [
    ("2026-01-01", "2026-01-01"),
    ("2026/1/1", "2026-01-01"),
    ("不是日期", None),
])
def test_parse_date_cases(text: str, expected: str | None) -> None:
    assert parse_date(text) == expected
