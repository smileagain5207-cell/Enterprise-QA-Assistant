"""第一道筛子（AST 白名单）的用例。

这个文件里有一条**故意写成「应当放行」**的用例（test_known_bypass_passes_policy）：
`random._os` 是完整的 os 模块，白名单机制看不出来。把它钉在测试里，
是为了让「静态检查不是安全边界」这句话有据可查，而不是靠自觉。
"""

from __future__ import annotations

import pytest

from app.compute.policy import check_code


def rules(code: str) -> set[str]:
    return {v.rule for v in check_code(code)}


@pytest.mark.parametrize(
    "code",
    [
        "import os",
        "import os.path",
        "from socket import socket",
        "import subprocess",
        "import sys",
    ],
)
def test_blocks_dangerous_imports(code):
    assert "import" in rules(code)


def test_blocks_eval_exec_open():
    assert rules("eval('1+1')") == {"builtin"}
    assert rules("exec('x=1')") == {"builtin"}
    assert rules("open('/etc/passwd').read()") == {"builtin"}
    assert rules("__import__('os')") == {"builtin"}
    assert rules("getattr(x, 'y')") == {"builtin"}


def test_blocks_magic_attributes():
    assert "attribute" in rules("x = ().__class__.__bases__")
    assert "name" in rules("print(__builtins__)")


def test_syntax_error_is_a_violation():
    assert rules("def f(:") == {"syntax"}


@pytest.mark.parametrize(
    "code",
    [
        "import json\nprint(json.dumps({'total': 1+2}))",
        "from statistics import mean\nprint(mean([1, 2, 3]))",
        "import pandas as pd\nprint(len(pd.DataFrame({'a': [1]})))",
        "total = sum(r['amount'] for r in DATA['rows'])\nprint(total)",
    ],
)
def test_allows_pure_computation(code):
    assert check_code(code) == []


def test_known_bypass_passes_policy():
    """已知缺口：random 模块自己 import 了 os → 白名单检查不出来。

    这条不是 bug 的辩护，是**边界声明**：这类代码必须由容器兜住
    （见 compute/executor.py 的 network/read-only/non-root/资源四道门）。
    """
    code = "import random\nos = random._os\nprint(os.getcwd())"
    assert check_code(code) == []


def test_violation_carries_line_number():
    violation = check_code("x = 1\ny = 2\nimport os\n")[0]
    assert violation.line == 3
    assert violation.as_dict()["rule"] == "import"
