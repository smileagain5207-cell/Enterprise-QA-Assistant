"""模型生成代码的执行层（两级计算）。

设计取舍：
  * 数值题优先走表达式求值（纯进程内、0ms、零风险），只有走不通时才起容器跑代码。
    这不是为了省资源，而是为了让「沙箱」这个词名副其实 —— 面试/评审问「算个加法为什么要
    起容器」时，答案是「它不需要，所以它没起」。
  * 隔离只在真正执行不可信代码时出现，且四个维度同时上：网络、文件系统、身份/能力、资源。
    少一个维度就不叫隔离（详见 executor.py 顶部）。
  * 静态策略（policy.py）只是省钱的第一道筛子，永远可被绕过（本模块自己就有绕过用例，
    见 tests/test_compute_policy.py），真正的边界在容器。
"""

from __future__ import annotations

from .expr import ExpressionRejected, evaluate_expression
from .policy import Violation, check_code
from .service import compute, limits
from .tool import COMPUTE_TOOL, TOOL_NAME, dispatch, run_compute

__all__ = [
    "COMPUTE_TOOL",
    "TOOL_NAME",
    "ExpressionRejected",
    "Violation",
    "check_code",
    "compute",
    "dispatch",
    "evaluate_expression",
    "limits",
    "run_compute",
]
