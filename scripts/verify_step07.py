"""Step 07（引用页码精确化）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step07.py"

做法：现场生成一个 5 页 PDF，每页写入可识别文本（第 N 页专用页码），
解析 → 切分 → 断言每个切片 page_from/page_to 与其内容所在真实页一致。
"""

from __future__ import annotations

import asyncio
import sys
import tempfile
from pathlib import Path

from app.rag.chunker import PageLocator, chunk_text
from app.rag.parser import parse_file

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def _make_pdf(path: Path, n_pages: int = 5) -> list[str]:
    import fitz

    doc = fitz.open()
    texts = []
    for i in range(1, n_pages + 1):
        t = (
            f"PageMarker{i:02d} 这是第 {i} 页的正文。"
            f"本页用于验证引用页码与原文一致，关键词 PAGE{i}KEY。"
            + ("补充内容。" * 20)
        )
        texts.append(t)
        page = doc.new_page()
        page.insert_textbox(fitz.Rect(50, 50, 545, 780), t, fontsize=11, fontname="china-s")
    doc.save(str(path))
    doc.close()
    return texts


async def main() -> int:
    print("=== Part A: 单元（PageLocator 行为） ===")
    pages = ["第一页内容 AAA", "第二页内容 BBB", "第三页内容 CCC"]
    loc = PageLocator(pages)
    pf, pt = loc.locate("第二页内容")
    check("能定位到第 2 页", (pf, pt) == (2, 2), f"page=({pf},{pt})")
    pf, pt = loc.locate("完全不存在的内容 ZZZ")
    check("找不到时返回 None（不给错页码）", (pf, pt) == (None, None), f"page=({pf},{pt})")

    chunks = chunk_text("纯文本内容，没有任何分页信息。" * 40, 200, 40)
    check("无 pages 时页码为 None", all(c["page_from"] is None for c in chunks), f"n={len(chunks)}")

    print("=== Part B: 真实 PDF 端到端 ===")
    with tempfile.TemporaryDirectory() as td:
        pdf = Path(td) / "pagetest.pdf"
        texts = _make_pdf(pdf)
        parsed = await parse_file(str(pdf))
        check("PDF 解析出 pages 列表", len(parsed.get("pages") or []) == 5, f"pages={len(parsed.get('pages') or [])}")
        check("page_count=5", parsed["page_count"] == 5, f"page_count={parsed['page_count']}")

        cs = chunk_text(parsed["text"], 300, 60, parsed["page_count"], parsed["pages"])
        check("切分出多个片段", len(cs) > 1, f"chunks={len(cs)}")

        # 每个片段：内容里出现的 PageMarkerNN 必须与 page_from..page_to 区间一致
        bad = []
        for c in cs:
            marks = [w for w in c["content"].split() if w.startswith("PageMarker")]
            nums = {int(m.replace("PageMarker", "")[:2]) for m in marks}
            if not nums:
                continue
            lo, hi = c["page_from"], c["page_to"]
            if lo is None:
                bad.append((c["seq"], "None", sorted(nums)))
                continue
            if not all(lo <= n <= hi for n in nums):
                bad.append((c["seq"], f"{lo}-{hi}", sorted(nums)))
        check("所有带页标记的切片页码与真实页一致", not bad, f"bad={bad[:5]}")

        # 页码不能超出页数
        over = [c["seq"] for c in cs if c["page_to"] and c["page_to"] > 5]
        check("页码不超过总页数", not over, f"over={over}")

        # 至少有一个切片拿到了页码（证明映射真的生效，而不是全部 None）
        with_page = [c for c in cs if c["page_from"]]
        check("确有切片拿到页码", len(with_page) > 0, f"with_page={len(with_page)}/{len(cs)}")
        print(f"  示例: seq={cs[0]['seq']} page={cs[0]['page_from']}-{cs[0]['page_to']} "
              f"content={cs[0]['content'][:30]!r}")

    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
