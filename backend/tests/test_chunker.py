"""切分与页码定位的单元测试（不依赖 PDF 文件）。"""

from __future__ import annotations

from app.rag.chunker import PageLocator, _sections, chunk_text


def test_sections_by_heading() -> None:
    text = "# 一级\n正文A\n## 二级\n正文B"
    secs = _sections(text)
    titles = [s[0] for s in secs]
    assert "一级" in titles
    assert "一级 > 二级" in titles


def test_chunk_text_no_pages_yields_none_pages() -> None:
    chunks = chunk_text("句子。" * 300, chunk_size=200, chunk_overlap=40)
    assert chunks
    assert all(c["page_from"] is None for c in chunks)
    assert all(c["page_to"] is None for c in chunks)


def test_chunk_seq_is_continuous() -> None:
    chunks = chunk_text("段落内容。" * 200, chunk_size=150, chunk_overlap=30)
    assert [c["seq"] for c in chunks] == list(range(len(chunks)))


def test_page_locator_hits_right_page() -> None:
    pages = ["alpha beta", "gamma delta", "epsilon zeta"]
    loc = PageLocator(pages)
    assert loc.enabled
    assert loc.locate("gamma delta") == (2, 2)
    assert loc.locate("epsilon zeta") == (3, 3)


def test_page_locator_whitespace_insensitive() -> None:
    pages = ["第 一 页\n内容", "第二页\n内容"]
    loc = PageLocator(pages)
    # 压缩空白后应能命中
    assert loc.locate("第二页内容") == (2, 2)


def test_page_locator_missing_returns_none() -> None:
    loc = PageLocator(["abc", "def"])
    assert loc.locate("完全不存在的文本") == (None, None)


def test_page_locator_disabled_without_pages() -> None:
    loc = PageLocator([])
    assert not loc.enabled
    assert loc.locate("anything") == (None, None)


def test_chunk_with_pages_assigns_real_page() -> None:
    pages = ["第一页的正文内容。" * 5, "第二页的正文内容。" * 5]
    chunks = chunk_text("\n\n".join(pages), chunk_size=120, chunk_overlap=20, page_count=2, pages=pages)
    assert chunks
    assert any(c["page_from"] for c in chunks)
    for c in chunks:
        if c["page_from"]:
            assert 1 <= c["page_from"] <= 2
            assert 1 <= c["page_to"] <= 2
