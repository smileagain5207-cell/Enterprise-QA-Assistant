"""引用编号校验的单元测试。"""

from __future__ import annotations

from app.rag.citecheck import check_refs, extract_refs


def test_extract_refs_in_order_dedup() -> None:
    assert extract_refs("依据 [2] 和 [1]，再看 [2]。") == [2, 1]


def test_extract_refs_empty() -> None:
    assert extract_refs("没有引用的回答") == []
    assert extract_refs("") == []


def test_check_refs_all_valid() -> None:
    r = check_refs("看 [1][3]", 3)
    assert r["ok"] is True
    assert r["invalid"] == []
    assert r["valid_count"] == 2


def test_check_refs_out_of_range() -> None:
    r = check_refs("看 [7]，还有 [2]", 6)
    assert r["ok"] is False
    assert r["invalid"] == [7]
    assert r["valid_count"] == 1


def test_check_refs_zero_is_invalid() -> None:
    r = check_refs("看 [0]", 3)
    assert r["ok"] is False
    assert r["invalid"] == [0]


def test_check_refs_when_no_citations() -> None:
    r = check_refs("看 [1]", 0)
    assert r["ok"] is False
    assert r["n_citations"] == 0


def test_refs_with_three_digits_supported() -> None:
    assert extract_refs("[123]") == [123]
    # 四位及以上不当作引用，避免把年份等误判
    assert extract_refs("[2024]") == []
