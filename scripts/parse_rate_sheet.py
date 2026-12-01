"""把一份运价文件解析成标准 JSON 并打印（也可 --json 输出到文件）。

用法：
    python scripts/parse_rate_sheet.py _samples/xlsx/船司A-多级表头.xlsx
    python scripts/parse_rate_sheet.py _samples/pdf/船司A-多级表头.pdf --json out.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
sys.stdout.reconfigure(encoding="utf-8")

from app.tables import parse_rate_file  # noqa: E402
from app.tables.service import parse_rate_file_async  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("file")
    ap.add_argument("--json", help="把完整 JSON 写到这个路径")
    ap.add_argument("--quiet", action="store_true", help="只打印摘要")
    args = ap.parse_args()

    result = asyncio.run(parse_rate_file_async(args.file))
    m = result.metrics()

    print(f"文件：{Path(args.file).name}")
    print(f"通道：{result.source}   模板指纹：{result.template_fp}   工作表：{result.sheets}")
    print(f"条目：{m['records']}   问题：error {m['errors']} / warn {m['warnings']}   "
          f"需人工复核：{m['needs_review']}")

    if not args.quiet:
        for table in result.tables:
            print(f"\n── 工作表「{table.sheet}」 表头 {table.header_rows} 行")
            print("   列映射：")
            for role, label in table.columns.items():
                print(f"     {role:16s} ← {label}")
            for rec in table.records:
                route = rec.route or " → ".join(x for x in (rec.origin, rec.dest) if x)
                prices = "，".join(f"{b} {p:g}" for b, p in sorted(rec.box_prices.items()))
                span = f"{rec.valid_from or '?'}~{rec.valid_to or '?'}"
                print(f"   • {route}  {prices} {rec.currency}  有效期 {span}")
                print(f"     溯源：{rec.provenance}")
            if table.totals:
                print(f"   合计行：{table.totals}")

        if result.errors or result.warnings:
            print("\n── 校验问题")
            for issue in [*result.errors, *result.warnings]:
                print(f"   [{issue.level}] {issue.code}: {issue.message}  @{issue.cell or '-'}")

    if args.json:
        Path(args.json).write_text(
            json.dumps(result.to_json(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        print(f"\n完整 JSON 已写入 {args.json}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
