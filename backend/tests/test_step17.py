"""Step 17（P2 批次 A）的单元测试：心跳、过滤条件、缓存作用域、重试分类。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.api.chat import ChatIn, _with_heartbeat
from app.rag.indexer import is_retryable
from app.rag.search import _filter_cond, _scope_key


async def _slow(n: int, delay: float):
    for i in range(n):
        await asyncio.sleep(delay)
        yield f"ev{i}"


async def test_heartbeat_inserted() -> None:
    pings = 0
    data: list[str] = []
    async for item in _with_heartbeat(_slow(2, 0.2), 0.05):
        if item == ": ping\n\n":
            pings += 1
        else:
            data.append(item)
    assert pings >= 1
    assert data == ["ev0", "ev1"]


async def test_heartbeat_fast_stream_has_no_ping() -> None:
    items = [i async for i in _with_heartbeat(_slow(2, 0.0), 5.0)]
    assert items == ["ev0", "ev1"]


async def test_heartbeat_propagates_exception() -> None:
    async def boom():
        yield "a"
        raise RuntimeError("upstream died")

    got = []
    with pytest.raises(RuntimeError):
        async for item in _with_heartbeat(boom(), 5.0):
            got.append(item)
    assert got == ["a"]


def test_filter_cond_empty() -> None:
    assert _filter_cond(None, 5) == ("", [])
    assert _filter_cond({}, 5) == ("", [])


def test_filter_cond_placeholders() -> None:
    sql, args = _filter_cond({"doc_ids": ["a", "b"]}, 5)
    assert "$5::uuid[]" in sql
    assert args == [["a", "b"]]


def test_filter_cond_ext_normalized() -> None:
    sql, args = _filter_cond({"doc_ext": [".PDF", "Docx"]}, 5)
    assert "$5::text[]" in sql
    assert args[0] == ["pdf", "docx"]


def test_filter_cond_department() -> None:
    sql, args = _filter_cond({"department": " 研发 "}, 5)
    assert "d.department = $5" in sql
    assert args == ["研发"]


def test_filter_cond_all_three() -> None:
    sql, args = _filter_cond({"doc_ids": ["a"], "doc_ext": ["pdf"], "department": "d"}, 5)
    assert "$5" in sql and "$6" in sql and "$7" in sql
    assert len(args) == 3


def test_scope_key_isolated_by_user() -> None:
    a = {"id": "1", "role": "user", "department": "d"}
    b = {"id": "2", "role": "user", "department": "d"}
    assert _scope_key(a) != _scope_key(b)


def test_scope_key_isolated_by_department() -> None:
    a = {"id": "1", "role": "user", "department": "d1"}
    b = {"id": "1", "role": "user", "department": "d2"}
    assert _scope_key(a) != _scope_key(b)


def test_scope_key_anon() -> None:
    assert _scope_key(None) == "anon"


def test_retryable_timeout() -> None:
    assert is_retryable(TimeoutError()) is True


def test_retryable_transport() -> None:
    assert is_retryable(httpx.ConnectError("x")) is True


def test_not_retryable_value_error() -> None:
    assert is_retryable(ValueError("unsupported")) is False


def test_chat_in_filters() -> None:
    p = ChatIn(question="q", doc_ext=[".PDF"], department=" 研发 ")
    f = p.filters()
    assert f == {"doc_ext": [".PDF"], "department": " 研发 "}


def test_chat_in_no_filters() -> None:
    assert ChatIn(question="q").filters() is None
