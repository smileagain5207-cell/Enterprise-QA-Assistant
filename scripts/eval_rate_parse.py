"""解析质量回放：把样本跑一遍，和真值逐字段对账。

指标口径（写清楚，否则数字没法比）：
  * 字段级 precision/recall —— 以「记录 × 字段」为单位。一条记录里的
    origin/dest/carrier/20GP/40GP/40HQ/valid_from/valid_to 各算一个字段；
    值完全相等才算对（价格按数值比，日期按 ISO 比）。
  * 记录召回 —— 真值里的记录在结果里能不能找到（按 origin+dest 或 route 匹配）。
  * 模板指纹 —— 同一份文件跑两次指纹必须一致，否则「模板复用」无从谈起。
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
sys.stdout.reconfigure(encoding="utf-8")

from app.tables import parse_rate_file  # noqa: E402
from app.tables.service import parse_rate_file_async  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SAMPLES = ROOT / "_samples"

FIELDS = ("origin", "dest", "carrier", "valid_from", "valid_to")


def _norm(value):
    if value is None:
        return None
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return value


def _match_key(rec: dict) -> tuple:
    route = (rec.get("route") or "").strip()
    origin = (rec.get("origin") or "").strip()
    dest = (rec.get("dest") or "").strip()
    return (route, origin, dest)


def evaluate(sample_path: Path, truth: dict) -> dict:
    """完整通道（含图片/扫描件）；同一份文件跑两次验证指纹稳定。"""
    result = asyncio.run(parse_rate_file_async(sample_path))
    fp_again = asyncio.run(parse_rate_file_async(sample_path)).template_fp

    flat: list[dict] = []
    for table in result.tables:
        for rec in table.records:
            row = {f: getattr(rec, f) for f in FIELDS}
            row.update({box: price for box, price in rec.box_prices.items()})
            row["_key"] = _match_key({"route": rec.route, "origin": rec.origin, "dest": rec.dest})
            row["_prov"] = rec.provenance
            flat.append(row)

    expected = truth.get("rows", [])
    matched_pairs = []
    used = set()
    for exp in expected:
        key = _match_key(exp)
        for i, got in enumerate(flat):
            if i in used:
                continue
            if got["_key"] == key or (key[0] and got["_key"][0] == key[0]):
                matched_pairs.append((exp, got))
                used.add(i)
                break

    tp = fp = fn = 0
    missing: list[str] = []
    wrong: list[str] = []
    for exp, got in matched_pairs:
        checked = [*FIELDS, *(b for b in exp if b in ("20GP", "40GP", "40HQ"))]
        for field in checked:
            exp_val = _norm(exp.get(field))
            got_val = _norm(got.get(field))
            if exp_val is None and field not in exp:
                continue
            if got_val == exp_val:
                tp += 1
                fp += 1 if got_val is not None else 0
            else:
                fn += 1
                if got_val is None:
                    missing.append(f"{key_of(exp)}.{field}")
                else:
                    wrong.append(f"{key_of(exp)}.{field}: 期望 {exp_val} 实得 {got_val}")
                if got_val is not None:
                    fp += 1

    recall = tp / (tp + fn) if tp + fn else 0.0
    precision = tp / fp if fp else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    totals_ok = None
    if truth.get("expected_totals"):
        got_totals = {}
        for t in result.tables:
            got_totals.update(t.totals)
        totals_ok = all(
            abs((got_totals.get(box) or 0) - val) < 0.01
            for box, val in truth["expected_totals"].items()
        )

    prov_ok = None
    spot_map = truth.get("provenance_spot") or {}
    if flat and spot_map:
        if result.source == "xlsx":
            spot = spot_map.get("rows[0].40HQ") or spot_map.get("rows[0].20GP")
            prov_ok = bool(spot) and spot in flat[0]["_prov"].values()
        else:
            # PDF/图片拿不到 Excel 式坐标，只看“每个字段都能指回页内位置”
            prov_ok = all(
                str(v).startswith(("p", "img:")) for v in flat[0]["_prov"].values()
            ) and bool(flat[0]["_prov"])

    return {
        "sample": truth["file"],
        "expected_rows": len(expected),
        "found_rows": len(flat),
        "matched_rows": len(matched_pairs),
        "field_precision": round(precision, 3),
        "field_recall": round(recall, 3),
        "field_f1": round(f1, 3),
        "totals_ok": totals_ok,
        "provenance_ok": prov_ok,
        "template_fp": result.template_fp,
        "fp_stable": result.template_fp == fp_again,
        "needs_review": result.needs_review,
        "errors": [i.code for i in result.errors],
        "warnings": [i.code for i in result.warnings],
        "missing": missing[:6],
        "wrong": wrong[:6],
    }


def key_of(exp: dict) -> str:
    return "→".join(x for x in (exp.get("origin"), exp.get("dest")) if x) or (exp.get("route") or "?")


def main() -> int:
    truths = json.loads((SAMPLES / "truth" / "all.json").read_text(encoding="utf-8"))
    rows = []
    for truth in truths:
        path = SAMPLES / "xlsx" / truth["file"]
        rows.append(evaluate(path, truth))

    # PDF / 图片 / 扫描件：同一份内容，不同载体（模板指纹不同，属正常）
    pdf_truth = dict(truths[0])
    extra = [
        SAMPLES / "pdf" / "船司A-多级表头.pdf",
        SAMPLES / "image" / "船司A-多级表头-第1页.png",
        SAMPLES / "pdf" / "船司A-扫描件.pdf",
    ]
    for path in extra:
        if not path.exists():
            continue
        r = evaluate(path, pdf_truth)
        r["sample"] = path.name
        rows.append(r)

    print(f"{'样本':<28}{'行(期望/找到/匹配)':<20}{'P':<8}{'R':<8}{'F1':<8}"
          f"{'合计':<6}{'溯源':<6}{'指纹稳定':<8}")
    for r in rows:
        print(f"{r['sample']:<28}"
              f"{r['expected_rows']}/{r['found_rows']}/{r['matched_rows']:<12}"
              f"{r['field_precision']:<8}{r['field_recall']:<8}{r['field_f1']:<8}"
              f"{str(r['totals_ok']):<6}{str(r['provenance_ok']):<6}{str(r['fp_stable']):<8}")

    print("\n── 明细")
    for r in rows:
        if r["missing"] or r["wrong"] or r["errors"] or r["warnings"]:
            print(f"[{r['sample']}]")
            for tag, items in (("漏", r["missing"]), ("错", r["wrong"]),
                               ("error", r["errors"]), ("warn", r["warnings"])):
                for item in items:
                    print(f"   {tag}: {item}")

    avg_f1 = sum(r["field_f1"] for r in rows) / len(rows)
    print(f"\n字段级 F1 平均：{avg_f1:.3f}   样本数：{len(rows)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
