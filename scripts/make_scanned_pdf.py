"""把渲染好的 PNG 包成「无文本层」的 PDF，用来验证扫描件通道（跑完即删）。"""

from __future__ import annotations

import sys
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "backend"))

ROOT = Path(__file__).resolve().parent.parent
png = ROOT / "_samples" / "image" / "船司A-多级表头-第1页.png"
out = ROOT / "_samples" / "pdf" / "船司A-扫描件.pdf"

import fitz  # noqa: E402

img = fitz.open(str(png))
rect = img[0].rect
doc = fitz.open()
page = doc.new_page(width=rect.width, height=rect.height)
page.insert_image(rect, filename=str(png))
doc.save(str(out))
doc.close()
img.close()

# 确认没有文本层
with fitz.open(str(out)) as check:
    text = check[0].get_text("text").strip()
print(f"已生成 {out.name}，文本层长度={len(text)}（0 表示确实是扫描件）")
