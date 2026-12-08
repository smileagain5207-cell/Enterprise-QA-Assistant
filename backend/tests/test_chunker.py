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


def test_short_sections_are_not_dropped() -> None:
    """短条文文档不能被切出 0 片。

    回归用例：制度类文档每个小节只有一行（<20 字），旧实现里 `_pack` 的
    「去掉重叠尾巴」清洗会把它们全部过滤掉，整篇文档变成 0 片 → 入库报
    「未从该文件识别到可用内容」。
    """
    text = (
        "# 数据权限分级\n\n## 公开级\n\n1 级，全公司可见\n\n"
        "## 部门级\n\n2 级，仅本部门可见\n\n## 个人级\n\n3 级，仅上传者可见"
    )
    chunks = chunk_text(text, chunk_size=700, chunk_overlap=120)
    assert chunks, "短条目文档不应切出 0 片"
    assert "仅本部门可见" in "".join(c["content"] for c in chunks)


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
