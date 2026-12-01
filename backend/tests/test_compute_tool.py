"""工具层（function calling / MCP）用例：schema 契约 + 分派 + 结果回灌格式。"""

from __future__ import annotations

import json

import pytest

from app.compute.tool import COMPUTE_TOOL, TOOL_NAME, dispatch, run_compute, tool_result_message


def test_schema_shape():
    assert COMPUTE_TOOL["type"] == "function"
    fn = COMPUTE_TOOL["function"]
    assert fn["name"] == TOOL_NAME
    assert fn["parameters"]["required"] == ["code"]
    assert set(fn["parameters"]["properties"]) == {"code", "data", "timeout_ms"}
    assert fn["parameters"]["properties"]["timeout_ms"]["maximum"] == 30000


def test_dispatch_unknown_tool():
    assert "unknown tool" in dispatch("delete_everything", {})["error"]


def test_dispatch_runs_expression_path():
    result = dispatch(TOOL_NAME, {"code": "(128400 + 96000) * 0.06"})
    assert result["path"] == "expr"
    assert result["value"] == pytest.approx(13464.0)


@pytest.mark.asyncio
async def test_run_compute_reports_invalid_code():
    result = await run_compute(code="import os\nos.remove('/tmp/x')")
    assert result["violations"][0]["rule"] == "import"
    assert result["duration_ms"] == 0


def test_tool_result_message_is_compact_json():
    text = tool_result_message(
        {"path": "expr", "stdout": "", "exit_code": 0, "timed_out": False, "stderr": ""}
    )
    payload = json.loads(text)
    assert payload["path"] == "expr"
    # value 必须带：表达式路径的结果只在这里，丢掉就等于什么都没算
    assert set(payload) == {"path", "value", "stdout", "exit_code", "timed_out", "stderr"}
    assert payload["value"] is None


def test_tool_result_message_keeps_expr_value():
    payload = json.loads(
        tool_result_message({"path": "expr", "value": 13464.0, "duration_ms": 0})
    )
    assert payload["value"] == 13464.0


def test_tool_result_message_includes_error_fields():
    payload = json.loads(tool_result_message({"error": "invalid", "detail": "白名单拒绝"}))
    assert payload["error"] == "invalid"
    assert payload["detail"] == "白名单拒绝"
