"""更难的真实版式评测：多级表头 3 层、纵向合并、行内说明、长表、无合并（xls 风格）。

与 `eval_rate_parse.py` 的区别：
    那个跑的是「工整样本」，用来防回归；这个故意做脏——纵向合并、行内说明、
    200 行长表、无合并拓扑——用来给出**可对外报的字段准确率**。

指标口径：
    字段准确率 = 正确字段数 / 应得字段数。
    应得字段 = 真值里每条记录的 origin/dest/carrier/valid_from/valid_to/20GP/40GP/40HQ 中，
    真值里有值的那些。值必须完全相等（价格按数值，日期按 ISO）。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))
sys.stdout.reconfigure(encoding="utf-8")

from openpyxl import Workbook  # noqa: E402

from app.tables import parse_rate_file  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "_samples" / "hard"
OUT.mkdir(parents=True, exist_ok=True)

BOXES = ["20GP", "40GP", "40HQ"]
FIELDS = [*BOXES, "origin", "dest", "carrier", "valid_from", "valid_to"]


def _base_sheet(ws, title: str, header_rows: int, rows: list[list], notes: list[str] | None = None) -> None:
    ws["A1"] = title
    ws.merge_cells("A1:H1")
    for r in rows:
        ws.append(r)
    for note in notes or []:
        ws.append([note])


def sample_three_level() -> tuple[Path, dict]:
    """三级表头：大区 / 航线信息 / 箱型，纵向合并同一航线的两行。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["COSCO 2026Q2 美线运价"])
    ws.merge_cells("A1:H1")
    ws.append(["美西", "美西", "美西", "箱型价格（USD）", "箱型价格（USD）", "箱型价格（USD）", "有效期", "有效期"])
    ws.merge_cells("A2:B2")
    ws.merge_cells("D2:F2")
    ws.merge_cells("G2:H2")
    ws.append(["起运港", "目的港", "船司", "20GP", "40GP", "40HQ", "生效", "失效"])
    data = [
        ["上海", "洛杉矶", "COSCO", 1850, 2300, 2350, "2026-04-01", "2026-05-31"],
        ["上海", "长滩", "COSCO", 1820, 2260, 2320, "2026-04-01", "2026-05-31"],
        ["宁波", "洛杉矶", "COSCO", 1790, 2240, 2300, "2026-04-01", "2026-05-31"],
    ]
    for row in data:
        ws.append(row)
    ws.append(["合计", "", "", 5460, 6800, 6970, "", ""])
    ws.append(["备注：危险品另加 300/柜"])
    path = OUT / "三级表头.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": d[0], "dest": d[1], "carrier": d[2], "20GP": d[3], "40GP": d[4], "40HQ": d[5],
             "valid_from": d[6], "valid_to": d[7]}
            for d in data
        ]
    }
    return path, truth


def sample_vertical_merge() -> tuple[Path, dict]:
    """同一航线跨两行（纵向合并起运港/目的港），每行一个箱型。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "箱型", "价格", "有效期", "船司"])
    rows = [
        ["上海", "洛杉矶", "20GP", 1850, "2026-04-01~2026-05-31", "OOCL"],
        ["", "", "40HQ", 2350, "2026-04-01~2026-05-31", ""],
        ["宁波", "长滩", "20GP", 1790, "2026-04-01~2026-05-31", "OOCL"],
        ["", "", "40HQ", 2300, "2026-04-01~2026-05-31", ""],
    ]
    for r in rows:
        ws.append(r)
    ws.merge_cells("A2:A3")
    ws.merge_cells("B2:B3")
    ws.merge_cells("E2:E3")
    ws.merge_cells("F2:F3")
    ws.merge_cells("A4:A5")
    ws.merge_cells("B4:B5")
    ws.merge_cells("E4:E5")
    ws.merge_cells("F4:F5")
    path = OUT / "纵向合并-长表.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "洛杉矶", "carrier": "OOCL", "20GP": 1850, "40HQ": 2350,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
            {"origin": "宁波", "dest": "长滩", "carrier": "OOCL", "20GP": 1790, "40HQ": 2300,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
        ]
    }
    return path, truth


def sample_inline_notes() -> tuple[Path, dict]:
    """数据中间夹一行说明文字（真实文件里很常见）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "20GP", "40GP", "40HQ", "生效", "失效"])
    ws.append(["上海", "洛杉矶", 1850, 2300, 2350, "2026-04-01", "2026-05-31"])
    ws.append(["（以下为 5 月新增航线）"])
    ws.append(["宁波", "长滩", 1790, 2240, 2300, "2026-05-01", "2026-05-31"])
    path = OUT / "行内说明.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "洛杉矶", "20GP": 1850, "40GP": 2300, "40HQ": 2350,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
            {"origin": "宁波", "dest": "长滩", "20GP": 1790, "40GP": 2240, "40HQ": 2300,
             "valid_from": "2026-05-01", "valid_to": "2026-05-31"},
        ]
    }
    return path, truth


def sample_no_merge() -> tuple[Path, dict]:
    """无合并拓扑（模拟 xls 转过来）：表头拆成两行但不合并。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["航线", "", "", "价格", "价格", "价格", "有效期", ""])
    ws.append(["起运港", "目的港", "船司", "20GP", "40GP", "40HQ", "生效", "失效"])
    ws.append(["上海", "汉堡", "HAPAG", 2100, 3100, 3200, "2026-04-01", "2026-06-30"])
    path = OUT / "无合并-两行表头.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "汉堡", "carrier": "HAPAG", "20GP": 2100, "40GP": 3100,
             "40HQ": 3200, "valid_from": "2026-04-01", "valid_to": "2026-06-30"}
        ]
    }
    return path, truth


def sample_long_200() -> tuple[Path, dict]:
    """200 行长表：验证不丢行、不串行。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "20GP", "40GP", "40HQ", "生效", "失效"])
    rows = []
    for i in range(200):
        rows.append([f"港{i:03d}", f"目的{i:03d}", 1000 + i, 2000 + i, 3000 + i, "2026-04-01", "2026-05-31"])
        ws.append(rows[-1])
    path = OUT / "200行长表.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": r[0], "dest": r[1], "20GP": r[2], "40GP": r[3], "40HQ": r[4],
             "valid_from": r[5], "valid_to": r[6]}
            for r in rows
        ]
    }
    return path, truth


def sample_adversarial() -> tuple[Path, dict]:
    """真实文件里最常见的三种「不配合」：千分位+币种、斜线日期单横线、单位行。

    这几个不是造来堆数据的，是拿来暴露缺口的：跑完应该看到「有漏项但不多」，
    这才是能对外报的准确率，而不是对着规则写样本的 100%。
    """
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "20GP", "40GP", "有效期"])
    ws.append(["上海", "洛杉矶", "1,850 USD", "2,300", "2026/4/1-2026/5/31"])
    ws.append(["宁波", "长滩", "1,790", "2,240", "2026/4/1-2026/5/31"])
    path = OUT / "走格-千分位斜线日期.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "洛杉矶", "20GP": 1850, "40GP": 2300,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
            {"origin": "宁波", "dest": "长滩", "20GP": 1790, "40GP": 2240,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
        ]
    }
    return path, truth


def sample_unit_row() -> tuple[Path, dict]:
    """表头下多一行单位（USD / CBM），容易被当成数据行。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "20GP", "40HQ"])
    ws.append(["（单位）", "", "USD", "USD"])
    ws.append(["上海", "鹿特丹", 2050, 3200])
    path = OUT / "单位行.xlsx"
    wb.save(path)
    truth = {"rows": [{"origin": "上海", "dest": "鹿特丹", "20GP": 2050, "40HQ": 3200}]}
    return path, truth


def sample_pivot_two_measures() -> tuple[Path, dict]:
    """透视：维度是箱型 + 两个度量（运价 / 附加费），比单度量难一层。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "箱型", "运价", "附加费"])
    ws.append(["上海", "奥克兰", "20GP", 1450, 120])
    ws.append(["上海", "奥克兰", "40HQ", 1950, 180])
    ws.append(["盐田", "奥克兰", "20GP", 1380, 120])
    path = OUT / "透视-双度量.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "奥克兰", "20GP": 1450, "40HQ": 1950},
            {"origin": "盐田", "dest": "奥克兰", "20GP": 1380},
        ]
    }
    return path, truth


def sample_transposed() -> tuple[Path, dict]:
    """转置表：航线圈在列上、价格为行（真实票单偶尔这么排）。当前不支捤。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["项目", "上海→洛杉矶", "上海→长滩", "宁波→洛杉矶"])
    ws.append(["20GP", 1850, 1820, 1790])
    ws.append(["40HQ", 2350, 2320, 2300])
    path = OUT / "转置表.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "洛杉矶", "20GP": 1850, "40HQ": 2350},
            {"origin": "上海", "dest": "长滩", "20GP": 1820, "40HQ": 2320},
            {"origin": "宁波", "dest": "洛杉矶", "20GP": 1790, "40HQ": 2300},
        ]
    }
    return path, truth


def sample_note_with_numbers() -> tuple[Path, dict]:
    """备注行里带数字（容易被当成数据行）。"""
    wb = Workbook()
    ws = wb.active
    ws.title = "运价"
    ws.append(["起运港", "目的港", "20GP", "40HQ", "生效", "失效"])
    ws.append(["上海", "洛杉矶", 1850, 2350, "2026-04-01", "2026-05-31"])
    ws.append(["注：自 2026-04-15 起每柜加 30"])
    ws.append(["宁波", "长滩", 1790, 2300, "2026-04-01", "2026-05-31"])
    path = OUT / "备注含数字.xlsx"
    wb.save(path)
    truth = {
        "rows": [
            {"origin": "上海", "dest": "洛杉矶", "20GP": 1850, "40HQ": 2350,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
            {"origin": "宁波", "dest": "长滩", "20GP": 1790, "40HQ": 2300,
             "valid_from": "2026-04-01", "valid_to": "2026-05-31"},
        ]
    }
    return path, truth


BUILDERS = [sample_three_level, sample_vertical_merge, sample_inline_notes, sample_no_merge,
            sample_long_200, sample_adversarial, sample_unit_row, sample_pivot_two_measures,
            sample_transposed, sample_note_with_numbers]


def score(path: Path, truth: dict) -> dict:
    result = parse_rate_file(path)
    got = []
    for table in result.tables:
        for rec in table.records:
            row = {f: getattr(rec, f) for f in ("origin", "dest", "carrier", "valid_from", "valid_to")}
            row.update(rec.box_prices)
            got.append(row)

    def key(r: dict) -> tuple:
        return (r.get("origin"), r.get("dest"))

    total = correct = 0
    misses: list[str] = []
    for exp in truth["rows"]:
        match = next((g for g in got if key(g) == key(exp)), None)
        if match is None:
            fields = [f for f in FIELDS if exp.get(f) is not None]
            total += len(fields)
            misses.append(f"整行缺失 {key(exp)}")
            continue
        for f in FIELDS:
            if exp.get(f) is None:
                continue
            total += 1
            if _norm(match.get(f)) == _norm(exp.get(f)):
                correct += 1
            else:
                misses.append(f"{key(exp)}.{f}: 期望 {exp.get(f)} 实得 {match.get(f)}")

    acc = correct / total if total else 0.0
    return {
        "file": path.name,
        "expected": len(truth["rows"]),
        "found": len(got),
        "fields": total,
        "correct": correct,
        "accuracy": round(acc, 4),
        "issues": [i.code for i in result.errors],
        "misses": misses[:5],
    }


def _norm(v):
    if isinstance(v, float) and v.is_integer():
        return int(v)
    if isinstance(v, str):
        return v.strip()
    return v


def main() -> int:
    rows = []
    for builder in BUILDERS:
        path, truth = builder()
        rows.append(score(path, truth))

    print(f"{'样本':<24}{'期望行':<8}{'解析行':<8}{'字段':<8}{'正确':<8}{'准确率':<10}{'error'}")
    for r in rows:
        print(f"{r['file']:<24}{r['expected']:<8}{r['found']:<8}{r['fields']:<8}"
              f"{r['correct']:<8}{r['accuracy'] * 100:>6.2f}%   {r['issues']}")

    total_f = sum(r["fields"] for r in rows)
    total_c = sum(r["correct"] for r in rows)
    print(f"\n总体字段准确率：{total_c}/{total_f} = {total_c / total_f * 100:.2f}%")

    print("\n漏项抽样：")
    for r in rows:
        for m in r["misses"]:
            print(f"  [{r['file']}] {m}")
    (OUT / "score.json").write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
