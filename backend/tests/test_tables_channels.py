"""图片通道 / 跨页拼接 / 备注规则 / 模板缓存的测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.tables.image_loader import grid_from_vlm_payload
from app.tables.mapping_llm import parse_arbitration
from app.tables.model import Cell, SheetGrid
from app.tables.pdf_loader import stitch_pages
from app.tables.rules import compile_rules


# ── 1. 视觉模型返回 → 网格 ──────────────────────────────────────────────
def test_vlm_payload_becomes_grid() -> None:
    payload = {
        "title": "MAERSK 运价",
        "header_rows": 2,
        "rows": [
            ["起运港", "目的港", "20GP"],
            ["上海", "洛杉矶", "1850"],
            ["宁波", "长滩", "1790"],
        ],
        "merges": [[1, 1, 1, 2]],
    }
    grid = grid_from_vlm_payload(payload, page=1)

    assert grid.name == "MAERSK 运价"
    assert grid.source == "image"
    assert grid.merges == [(1, 1, 1, 2)]
    assert grid.value(2, 3) == "1850"
    # 图片没有 Excel 坐标，溯源到「页-行-列」
    assert grid.cell(2, 3).coord == "img:p1:r2c3"


def test_vlm_payload_ignores_bad_merges_and_short_rows() -> None:
    payload = {
        "rows": [["a", "b"], ["c"]],
        "merges": [[0, 0, 9, 9], ["x", 1, 2, 3]],
    }
    grid = grid_from_vlm_payload(payload)
    assert grid.merges == []
    assert grid.value(2, 2) is None       # 缺的格留空，不补造值


# ── 2. PDF 跨页拼接 ─────────────────────────────────────────────────────
def _grid(page: int, rows: list[list[str]]) -> SheetGrid:
    return SheetGrid(
        name=f"第{page}页表1",
        rows=[[Cell(value=v, row=i + 1, col=j + 1, coord=f"p{page}:r{i+1}c{j+1}") for j, v in enumerate(r)]
              for i, r in enumerate(rows)],
        source="pdf",
        page=page,
    )


def test_same_header_pages_are_stitched() -> None:
    g1 = _grid(1, [["起运港", "目的港"], ["上海", "洛杉矶"]])
    g2 = _grid(2, [["起运港", "目的港"], ["宁波", "长滩"]])
    out = stitch_pages([g1, g2])

    assert len(out) == 1
    assert out[0].max_row == 3                      # 第二页表头被丢掉
    assert out[0].value(3, 1) == "宁波"
    # 溯源仍指向真实页
    assert out[0].cell(3, 1).coord == "p2:r2c1"


def test_different_header_pages_stay_separate() -> None:
    g1 = _grid(1, [["起运港", "目的港"], ["上海", "洛杉矶"]])
    g2 = _grid(2, [["费用项", "单价"], ["THC", "120"]])
    out = stitch_pages([g1, g2])
    assert len(out) == 2


# ── 3. 备注规则编译 ─────────────────────────────────────────────────────
def test_compile_rules_extracts_surcharge_and_weight_limit() -> None:
    rules = compile_rules(["备注：以上为海运普货价，危险品另加 300/柜；THC 120/柜不含在报价内。",
                           "限重 21 吨，超出另加 80"])
    kinds = {r["type"] for r in rules}
    assert "surcharge" in kinds and "weight_limit" in kinds

    danger = next(r for r in rules if r["name"] == "危险品")
    assert danger["amount"] == 300 and danger["included"] is True

    excluded = next(r for r in rules if r["name"] == "THC")
    assert excluded["included"] is False

    limit = next(r for r in rules if r["type"] == "weight_limit")
    assert limit["limit_ton"] == 21 and limit["amount"] == 80


def test_compile_rules_keeps_unparsed_text() -> None:
    rules = compile_rules(["一切以最终确认为准"])
    assert rules == [{"type": "note", "text": "一切以最终确认为准"}]


# ── 4. 模型裁决结果解析 ─────────────────────────────────────────────────
def test_parse_arbitration_filters_illegal_roles() -> None:
    text = '```json\n{"columns":[{"index":0,"role":"origin"},{"index":1,"role":"乱写"},{"index":9,"role":"dest"}]}\n```'
    assert parse_arbitration(text, count=2) == [{"index": 0, "role": "origin"}]


def test_parse_arbitration_handles_garbage() -> None:
    assert parse_arbitration("模型说：我不确定", count=3) == []


# ── 5. 模板缓存 ─────────────────────────────────────────────────────────
def test_template_mapping_roundtrip(tmp_path: Path) -> None:
    from app.tables.mapping_llm import load_template_mapping, save_template_mapping

    assert load_template_mapping(str(tmp_path), "abc123") is None
    save_template_mapping(str(tmp_path), "abc123", {"总价20GP": "box:20GP"})
    assert load_template_mapping(str(tmp_path), "abc123") == {"总价20GP": "box:20GP"}


@pytest.mark.parametrize("text,expect", [
    ("危险品另加 300/柜", ("危险品", 300.0)),
    ("超重 +50/柜", ("超重", 50.0)),
])
def test_compile_rules_variants(text: str, expect: tuple[str, float]) -> None:
    rules = compile_rules([text])
    hit = [r for r in rules if r.get("name") == expect[0]]
    assert hit and hit[0]["amount"] == expect[1]


# ── 6. 图片里没有表格时的降级（OCR 转写）─────────────────────────────
@pytest.mark.asyncio
async def test_image_without_table_falls_back_to_ocr(monkeypatch, tmp_path: Path) -> None:
    """没有表格的图片（拓扑图/截图）不应该整份失败，而应转成可检索文字。"""
    from app.tables import image_loader, service

    png = tmp_path / "diagram.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    async def fake_load_image(path, page=1):
        return [SheetGrid(name="图片第1页", rows=[], merges=[], source="image", page=1)]

    async def fake_transcribe(path):
        return "应急指挥箱\n包含 MESH 基站、卫星终端、5G 聚合网关"

    monkeypatch.setattr(image_loader, "load_image", fake_load_image)
    monkeypatch.setattr(image_loader, "transcribe_image", fake_transcribe)

    result = await service.parse_rate_file_async(png)
    assert result.tables == []
    assert result.ocr_only is True
    assert result.texts and "MESH 基站" in result.texts[0]
    assert result.metrics()["ocr_only"] is True


@pytest.mark.asyncio
async def test_image_without_table_and_without_ocr_returns_empty(monkeypatch, tmp_path: Path) -> None:
    """连文字也转写不出来时，返回空结果（由上层决定报错文案），不抛异常。"""
    from app.tables import image_loader, service

    png = tmp_path / "blank.png"
    png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 32)

    async def fake_load_image(path, page=1):
        return [SheetGrid(name="图片第1页", rows=[], merges=[], source="image", page=1)]

    async def empty_transcribe(path):
        return "   "

    monkeypatch.setattr(image_loader, "load_image", fake_load_image)
    monkeypatch.setattr(image_loader, "transcribe_image", empty_transcribe)

    result = await service.parse_rate_file_async(png)
    assert result.texts == []
    assert result.ocr_only is False
