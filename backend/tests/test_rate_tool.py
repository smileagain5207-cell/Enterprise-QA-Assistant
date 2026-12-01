"""运价 SQL 工具的测试（不连数据库：用假 pool 记录 SQL 与参数）。"""

from __future__ import annotations

import json
import uuid
from datetime import date

import pytest

from app.tables.tool import RATE_TOOL, TOOL_NAME, run_rate_query

DOC_ID = uuid.uuid4()


class FakePool:
    """只实现 fetch 的最小假池子，返回预设行。"""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[tuple[str, tuple]] = []

    async def fetch(self, sql: str, *args):
        self.calls.append((sql, args))
        return self.rows


def _row(box_prices: dict, *, carrier="MAERSK", origin="上海", dest="洛杉矶") -> dict:
    return {
        "id": 1,
        "carrier": carrier,
        "origin": origin,
        "dest": dest,
        "route": None,
        "currency": "USD",
        "valid_from": date(2026, 1, 1),
        "valid_to": date(2026, 2, 15),
        "box_prices": box_prices,
        "surcharges": [],
        "remarks": [],
        "provenance": {"box_prices.20GP": "D4"},
        "confidence": 0.95,
        "sheet": "运价",
        "doc_id": DOC_ID,
        "status": "parsed",
    }


def test_sniff_accepts_images() -> None:
    """运价单截图要能传：png/jpg/webp/bmp 的魔数必须放行。"""
    from app.storage import sniff_problem

    assert sniff_problem(b"\x89PNG\r\n\x1a\n" + b"0" * 16, ".png") is None
    assert sniff_problem(b"\xff\xd8\xff\xe0" + b"0" * 16, ".jpg") is None
    assert sniff_problem(b"\xff\xd8\xff\xe0" + b"0" * 16, ".jpeg") is None
    assert sniff_problem(b"RIFF\x00\x00\x00\x00WEBPVP8 ", ".webp") is None
    assert sniff_problem(b"BM" + b"0" * 16, ".bmp") is None


def test_sniff_rejects_image_renamed_as_pdf() -> None:
    from app.storage import sniff_problem

    problem = sniff_problem(b"\x89PNG\r\n\x1a\n" + b"0" * 16, ".pdf")
    assert problem and ".png" in problem
    fn = RATE_TOOL["function"]
    assert RATE_TOOL["type"] == "function"
    assert fn["name"] == TOOL_NAME
    assert set(fn["parameters"]["required"]) == {"action"}
    assert "aggregate" in fn["parameters"]["properties"]["action"]["enum"]


@pytest.mark.asyncio
async def test_aggregate_sums_only_requested_box() -> None:
    pool = FakePool([_row({"20GP": 100.0}), _row({"20GP": 250.5, "40HQ": 900.0})])
    result = await run_rate_query(pool, [DOC_ID], {"action": "aggregate", "box": "20gp"})

    assert result["path"] == "sql"
    assert result["exit_code"] == 0
    payload = json.loads(result["stdout"])
    assert payload["count"] == 2
    assert payload["total"] == 350.5          # 只把 20GP 加起来
    assert payload["min"] == 100.0 and payload["max"] == 250.5
    # 只查本次命中的文档（越权隔离靠这里）
    assert "$1::uuid[]" in pool.calls[0][0]


@pytest.mark.asyncio
async def test_aggregate_without_matches_returns_zero_count() -> None:
    pool = FakePool([])
    result = await run_rate_query(pool, [DOC_ID], {"action": "aggregate", "box": "40HQ"})
    payload = json.loads(result["stdout"])
    assert payload["count"] == 0
    assert result["value"] == 0 or result["value"] is None


@pytest.mark.asyncio
async def test_list_honours_limit_and_filters() -> None:
    pool = FakePool([_row({"20GP": 100.0})])
    result = await run_rate_query(
        pool, [DOC_ID], {"action": "list", "carrier": "COSCO", "valid_on": "2026-01-15", "limit": 999}
    )
    payload = json.loads(result["stdout"])
    assert payload["action"] == "list" and payload["count"] == 1
    sql, args = pool.calls[0]
    assert "upper(r.carrier) = upper(" in sql
    # valid_on 必须变成 date 对象进 SQL 参数（字符串会触发 asyncpg toordinal）
    assert date(2026, 1, 15) in args
    assert args[-1] == 50                # limit 被夹到上限


@pytest.mark.asyncio
async def test_bad_arguments_do_not_raise() -> None:
    pool = FakePool([])
    no_box = await run_rate_query(pool, [DOC_ID], {"action": "aggregate"})
    assert no_box["error"] == "bad_arguments"

    bad_json = await run_rate_query(pool, [DOC_ID], "{not json")
    assert bad_json["error"] == "bad_arguments"

    unknown = await run_rate_query(pool, [DOC_ID], {"action": "drop table"})
    assert unknown["error"] == "bad_arguments"


@pytest.mark.asyncio
async def test_valid_on_is_passed_as_date_object() -> None:
    """valid_on 必须以 date 对象进 SQL，否则 asyncpg 报 toordinal（踩过两次）。"""
    pool = FakePool([_row({"20GP": 100.0})])
    await run_rate_query(pool, [DOC_ID], {"action": "list", "valid_on": "2026-01-15"})
    _, args = pool.calls[0]
    assert any(isinstance(a, date) for a in args)


@pytest.mark.asyncio
async def test_invalid_valid_on_is_rejected_early() -> None:
    pool = FakePool([])
    result = await run_rate_query(pool, [DOC_ID], {"action": "list", "valid_on": "下个月"})
    assert result["error"] == "query_failed" or result["error"] == "bad_arguments"
    assert "valid_on" in json.dumps(result, ensure_ascii=False)


@pytest.mark.asyncio
async def test_query_failure_is_reported_not_raised() -> None:
    class BoomPool:
        async def fetch(self, sql, *args):
            raise RuntimeError("connection lost")

    result = await run_rate_query(BoomPool(), [DOC_ID], {"action": "list"})
    assert result["error"] == "query_failed"
    assert "connection lost" in result["detail"]
