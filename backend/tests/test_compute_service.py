"""两级计算的编排层用例。

不需要 Docker 的部分（表达式路径、静态策略拦截）永远跑；
真正起容器的用例在 Docker 不可用时 skip，不让 CI 红。
"""

from __future__ import annotations

import pytest

from app.compute import service
from app.compute.service import compute


def _docker_available() -> bool:
    try:
        service.get_sandbox()
    except service.ComputeUnavailable:
        return False
    return True


pytestmark = pytest.mark.asyncio


async def test_pure_arithmetic_never_starts_a_container():
    result = await compute(code="(128400 + 96000) * 0.06")
    assert result["path"] == "expr"
    assert result["duration_ms"] == 0
    assert result["exit_code"] == 0
    assert result["value"] == pytest.approx(13464.0)


async def test_mode_expr_rejects_non_arithmetic():
    with pytest.raises(ValueError, match="不是纯算术表达式"):
        await compute(code="import json\nprint(1)", mode="expr")


async def test_static_policy_blocks_before_container():
    result = await compute(code="import os\nos.remove('/app/data.db')", mode="code")
    assert result["path"] == "sandbox"
    assert result["duration_ms"] == 0          # 一次容器都没启动
    assert result["exit_code"] is None
    assert result["violations"][0]["rule"] == "import"


async def test_code_too_large_is_rejected():
    with pytest.raises(ValueError, match="字节上限"):
        await compute(code="1" * 40000, mode="code")


@pytest.mark.skipif(not _docker_available(), reason="Docker 不可用，跳过真实执行用例")
async def test_sandbox_runs_code_with_data():
    result = await compute(
        code=(
            "import json\n"
            "rows = DATA['rows']\n"
            "print(json.dumps({'total': sum(r['amount'] for r in rows)}))\n"
        ),
        data={"rows": [{"amount": 1}, {"amount": 2}, {"amount": 4}]},
        mode="code",
    )
    assert result["path"] == "sandbox"
    assert result["exit_code"] == 0
    assert '{"total": 7}' in result["stdout"]


@pytest.mark.skipif(not _docker_available(), reason="Docker 不可用，跳过真实执行用例")
async def test_sandbox_timeout_is_reported():
    result = await compute(code="while True:\n    pass\n", mode="code", timeout_ms=1200)
    assert result["timed_out"] is True
    assert result["exit_code"] == 137
    assert result["duration_ms"] >= 1100


@pytest.mark.skipif(not _docker_available(), reason="Docker 不可用，跳过真实执行用例")
async def test_bypass_code_is_still_contained():
    """静态策略放行的代码，在容器里依然读不到 /etc/shadow。"""
    code = (
        "import random\n"
        "os = random._os\n"
        "try:\n"
        "    os.open('/etc/shadow', os.O_RDONLY)\n"
        "    print('LEAKED')\n"
        "except OSError as e:\n"
        "    print('BLOCKED', type(e).__name__)\n"
    )
    result = await compute(code=code, mode="code")
    assert "LEAKED" not in result["stdout"]
    assert "BLOCKED" in result["stdout"]


async def test_limits_shape():
    info = service.limits()
    assert info["sandbox"]["network"] == "none"
    assert info["sandbox"]["rootfs"] == "read-only"
    assert info["paths"] == ["expr", "sandbox"]
