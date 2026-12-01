"""造 5 份运价样本（含真值），覆盖真实业务里会遇到的版式。

产物：
  _samples/xlsx/船司A-多级表头.xlsx      三级合并表头 + 箱型横向展开 + 合计行 + 备注行 + 公式
  _samples/xlsx/船司B-交叉透视.xlsx      航线×箱型的交叉表（表头在行、箱型在列）
  _samples/xlsx/货代C-多Sheet附加费.xlsx  主表 + 附加费 sheet + 公式引用
  _samples/pdf/船司A-多级表头.pdf       由 xlsx 经 LibreOffice 导出（文本层，可被 pdfplumber 抽）
  _samples/image/船司B-透视-第1页.png    由 PDF 渲染（模拟扫描件/图片件）
  _samples/truth/*.json                  每份样本的期望结果（用于回放评测）

真值口径：金额为整数或两位小数；箱型价格按 20GP/40GP/40HQ 三列。
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "_samples"
(OUT / "xlsx").mkdir(parents=True, exist_ok=True)
(OUT / "pdf").mkdir(parents=True, exist_ok=True)
(OUT / "image").mkdir(parents=True, exist_ok=True)
(OUT / "truth").mkdir(parents=True, exist_ok=True)

THIN = Side(style="thin", color="999999")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
CENTER = Alignment(horizontal="center", vertical="center", wrap_text=True)
BOLD = Font(bold=True)


def _style(ws, cell_range: str) -> None:
    for row in ws[cell_range]:
        for cell in row:
            cell.border = BORDER
            cell.alignment = CENTER


# ── 样本 1：船司 A，三级合并表头 + 横箱型 + 合计行 + 备注行 + 公式 ──────────
def build_carrier_a() -> dict:
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    # 横向 + 按宽度缩到一页：样本导成 PDF/图片时列不会被裁掉
    ws.page_setup.orientation = "landscape"
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.sheet_properties.pageSetUpPr.fitToPage = True

    ws["A1"] = "MAERSK 2026 年 1-2 月出口运价（上海港）"
    ws.merge_cells("A1:H1")
    ws["A1"].font = Font(bold=True, size=13)

    # 第 2 行：一级表头（航线信息 / 箱型价格 / 有效期）
    ws["A2"] = "航线信息"
    ws.merge_cells("A2:C2")
    ws["D2"] = "箱型价格（USD）"
    ws.merge_cells("D2:F2")
    ws["G2"] = "有效期"
    ws.merge_cells("G2:H2")

    # 第 3 行：二级表头
    for col, text in zip("ABCDEFGH", ["起运港", "目的港", "船司", "20GP", "40GP", "40HQ", "生效", "失效"]):
        ws[f"{col}3"] = text

    rows = [
        ("上海", "洛杉矶", "MAERSK", 1850, 2300, 2350, "2026-01-01", "2026-02-15"),
        ("上海", "长滩", "MAERSK", 1820, 2260, 2320, "2026-01-01", "2026-02-15"),
        ("宁波", "洛杉矶", "MAERSK", 1790, 2240, 2300, "2026-01-01", "2026-02-15"),
    ]
    for i, r in enumerate(rows, start=4):
        for col, val in zip("ABCDEFGH", r):
            ws[f"{col}{i}"] = val

    total_row = 4 + len(rows)
    ws[f"A{total_row}"] = "合计"
    ws.merge_cells(f"A{total_row}:C{total_row}")
    for col in "DEF":
        ws[f"{col}{total_row}"] = f"=SUM({col}4:{col}{total_row - 1})"

    note_row = total_row + 1
    ws[f"A{note_row}"] = "备注：以上为海运普货价，危险品另加 300/柜；THC 120/柜不含在报价内。"
    ws.merge_cells(f"A{note_row}:H{note_row}")

    _style(ws, f"A2:H{total_row}")
    for col, width in zip("ABCDEFGH", [10, 12, 12, 10, 10, 10, 12, 12]):
        ws.column_dimensions[col].width = width

    # 第二个 sheet：说明（验证多 sheet 不串行）
    ws2 = wb.create_sheet("说明")
    ws2["A1"] = "口径"
    ws2["B1"] = "说明"
    ws2["A2"] = "币种"
    ws2["B2"] = "USD"
    ws2["A3"] = "报价基准"
    ws2["B3"] = "CY-CY，不含目的港费用"
    _style(ws2, "A1:B3")

    path = OUT / "xlsx" / "船司A-多级表头.xlsx"
    wb.save(path)

    truth = {
        "file": path.name,
        "template": "carrier_multiheader_v1",
        "carrier": "MAERSK",
        "currency": "USD",
        "sheets": ["运价", "说明"],
        "expected_rows": 3,
        "total_row_detected": True,
        "rows": [
            {"origin": "上海", "dest": "洛杉矶", "carrier": "MAERSK", "20GP": 1850, "40GP": 2300, "40HQ": 2350,
             "valid_from": "2026-01-01", "valid_to": "2026-02-15"},
            {"origin": "上海", "dest": "长滩", "carrier": "MAERSK", "20GP": 1820, "40GP": 2260, "40HQ": 2320,
             "valid_from": "2026-01-01", "valid_to": "2026-02-15"},
            {"origin": "宁波", "dest": "洛杉矶", "carrier": "MAERSK", "20GP": 1790, "40GP": 2240, "40HQ": 2300,
             "valid_from": "2026-01-01", "valid_to": "2026-02-15"},
        ],
        "expected_totals": {"20GP": 5460, "40GP": 6800, "40HQ": 6970},
        "remarks_contain": ["危险品", "THC"],
        "provenance_spot": {"rows[0].40HQ": "F4"},
    }
    return truth, path


# ── 样本 2：船司 B，交叉透视（起点在行、箱型在列、有效期在列） ─────────────
def build_carrier_b() -> dict:
    wb = Workbook()
    ws = wb.active
    ws.title = "美线"

    ws["A1"] = "COSCO 美线运价（2026-03 生效）"
    ws.merge_cells("A1:F1")
    ws["A1"].font = Font(bold=True, size=13)

    ws["A2"] = "起运港"
    ws["B2"] = "目的港"
    ws["C2"] = "20GP"
    ws["D2"] = "40GP"
    ws["E2"] = "40HQ"
    ws["F2"] = "有效期"

    rows = [
        ("上海", "奥克兰", 1450, 1900, 1950, "2026-03-01~2026-03-31"),
        ("上海", "西雅图", 1500, 1980, 2030, "2026-03-01~2026-03-31"),
        ("盐田", "奥克兰", 1380, 1820, 1870, "2026-03-01~2026-03-31"),
    ]
    for i, r in enumerate(rows, start=3):
        for col, val in zip("ABCDEF", r):
            ws[f"{col}{i}"] = val

    _style(ws, "A2:F5")
    for col, width in zip("ABCDEF", [10, 12, 10, 10, 10, 26]):
        ws.column_dimensions[col].width = width

    path = OUT / "xlsx" / "船司B-交叉透视.xlsx"
    wb.save(path)

    truth = {
        "file": path.name,
        "template": "carrier_pivot_v1",
        "carrier": "COSCO",
        "currency": "USD",
        "sheets": ["美线"],
        "expected_rows": 3,
        "rows": [
            {"origin": "上海", "dest": "奥克兰", "carrier": "COSCO", "20GP": 1450, "40GP": 1900, "40HQ": 1950,
             "valid_from": "2026-03-01", "valid_to": "2026-03-31"},
            {"origin": "上海", "dest": "西雅图", "carrier": "COSCO", "20GP": 1500, "40GP": 1980, "40HQ": 2030,
             "valid_from": "2026-03-01", "valid_to": "2026-03-31"},
            {"origin": "盐田", "dest": "奥克兰", "carrier": "COSCO", "20GP": 1380, "40GP": 1820, "40HQ": 1870,
             "valid_from": "2026-03-01", "valid_to": "2026-03-31"},
        ],
        "provenance_spot": {"rows[0].40HQ": "E3"},
    }
    return truth, path


# ── 样本 3：货代 C，多 sheet + 公式引用（附加费在另一个 sheet） ─────────────
def build_forwarder_c() -> dict:
    wb = Workbook()
    price = wb.active
    price.title = "报价"
    price["A1"] = "货代报价单（含附加费）"
    price.merge_cells("A1:E1")
    price["A1"].font = Font(bold=True, size=13)

    for col, text in zip("ABCDE", ["航线", "20GP", "40GP", "40HQ", "总价20GP"]):
        price[f"{col}2"] = text

    rows = [("上海-汉堡", 2100, 3200, 3300), ("上海-鹿特丹", 2050, 3100, 3200)]
    for i, (route, p20, p40, p40hq) in enumerate(rows, start=3):
        price[f"A{i}"] = route
        price[f"B{i}"] = p20
        price[f"C{i}"] = p40
        price[f"D{i}"] = p40hq
        # 总价 = 海运费 + 附加费单价（引用"附加费"sheet）
        price[f"E{i}"] = f"=B{i}+VLOOKUP(\"THC\",附加费!$A$2:$B$5,2,FALSE)"

    sur = wb.create_sheet("附加费")
    sur["A1"] = "费用项"
    sur["B1"] = "单价(USD)"
    sur["C1"] = "单位"
    for i, (name, amt, unit) in enumerate(
        [("THC", 120, "/柜"), ("DOC", 45, "/票"), ("SEAL", 12, "/柜"), ("AMS", 30, "/票")], start=2
    ):
        sur[f"A{i}"] = name
        sur[f"B{i}"] = amt
        sur[f"C{i}"] = unit

    _style(price, "A2:E4")
    _style(sur, "A1:C5")
    for col, width in zip("ABCDE", [16, 10, 10, 10, 12]):
        price.column_dimensions[col].width = width

    path = OUT / "xlsx" / "货代C-多Sheet附加费.xlsx"
    wb.save(path)

    truth = {
        "file": path.name,
        "template": "forwarder_multsheet_v1",
        "carrier": None,
        "currency": "USD",
        "sheets": ["报价", "附加费"],
        "expected_rows": 2,
        "rows": [
            {"route": "上海-汉堡", "20GP": 2100, "40GP": 3200, "40HQ": 3300},
            {"route": "上海-鹿特丹", "20GP": 2050, "40GP": 3100, "40HQ": 3200},
        ],
        "surcharges": [
            {"name": "THC", "amount": 120, "unit": "/柜"},
            {"name": "DOC", "amount": 45, "unit": "/票"},
            {"name": "SEAL", "amount": 12, "unit": "/柜"},
            {"name": "AMS", "amount": 30, "unit": "/票"},
        ],
        # 公式单元格：E3 = B3 + VLOOKUP(THC) = 2100 + 120
        "formula_check": {"sheet": "报价", "cell": "E3", "expected_value": 2220},
        "provenance_spot": {"rows[0].20GP": "B3", "surcharges[0].amount": "附加费!B2"},
    }
    return truth, path


def export_pdf(xlsx: Path) -> Path:
    """用 LibreOffice 把 xlsx 导成文本层 PDF（模拟船司系统导出的报价单）。"""
    outdir = OUT / "pdf"
    soffice = r"C:\Program Files\LibreOffice\program\soffice.exe"
    subprocess.run(
        [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(outdir), str(xlsx)],
        check=True, capture_output=True, timeout=180,
    )
    return outdir / (xlsx.stem + ".pdf")


def render_png(pdf: Path) -> Path:
    """把 PDF 第 1 页渲染成图片，模拟「截图/扫描件」通道。"""
    import fitz

    target = OUT / "image" / (pdf.stem + "-第1页.png")
    with fitz.open(str(pdf)) as doc:
        pix = doc[0].get_pixmap(dpi=144)
        pix.save(str(target))
    return target


def main() -> None:
    truths = []
    for builder in (build_carrier_a, build_carrier_b, build_forwarder_c):
        truth, path = builder()
        truths.append(truth)
        print(f"已生成 {path.relative_to(ROOT)}")

    pdf = export_pdf(OUT / "xlsx" / "船司A-多级表头.xlsx")
    print(f"已导出 {pdf.relative_to(ROOT)}")
    png = render_png(pdf)
    print(f"已渲染 {png.relative_to(ROOT)}")

    (OUT / "truth" / "all.json").write_text(
        json.dumps(truths, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for t in truths:
        (OUT / "truth" / (Path(t["file"]).stem + ".json")).write_text(
            json.dumps(t, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    print(f"真值已写入 _samples/truth/（{len(truths)} 份）")


if __name__ == "__main__":
    sys.exit(main())
