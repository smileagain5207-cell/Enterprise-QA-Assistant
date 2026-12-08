"""快照调试：看某个样本的 Table2D / 记录（跑完即删）。"""

from __future__ import annotations

import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parent.parent / "backend"
sys.path.insert(0, str(BACKEND))
sys.stdout.reconfigure(encoding="utf-8")

from app.tables.reconstruct import build_table, classify_rows, fill_merges  # noqa: E402
from app.tables.service import _load_sync, parse_rate_file  # noqa: E402

path = Path(sys.argv[1])
for grid in _load_sync(path):
    fill_merges(grid)
    table = build_table(grid)
    print(f"sheet={grid.name} header_rows={table.header_rows} data={len(table.data_rows)}")
    print("  headers:", [(h.col, h.leaf, h.parents) for h in table.headers])
    for i, row in enumerate(table.data_rows[:3]):
        print(f"  row{i}:", [c.value if c else None for c in row])

res = parse_rate_file(path)
print("\nrecords:")
for t in res.tables:
    for rec in t.records:
        print(" ", rec.origin, rec.dest, rec.box_prices, rec.valid_from, rec.valid_to, rec.carrier)
    print("  issues:", [(i.level, i.code, i.message) for i in t.issues][:4])
