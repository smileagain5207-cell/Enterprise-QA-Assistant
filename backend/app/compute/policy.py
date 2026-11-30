"""静态策略：AST 白名单（进容器前的第一道筛子）。

为什么用 AST 而不是正则/关键字黑名单：
  * 正则会误杀（正文里出现 "os" 就拦），也会漏（`__import__("o"+"s")`）；
  * AST 能区分「导入」「调用」「属性访问」，还能给出行号，拒绝理由可以直接回给模型让它改。

**本模块不是安全边界**。白名单机制天生滞后，现成的绕过就在本仓库的测试里：
    import random
    os = random._os      # random 模块自己 import 了 os，于是它是完整的 os 模块
这段代码 `check_code()` 一条违规都报不出来。同类还有 `collections._sys`、`calendar.sys`。
想靠「禁止属性名 _os / _sys」去堵就是打地鼠，第三方包里还有无数条路径。

所以口径只有一句：静态检查负责「快、便宜、拦住 90% 的明显错误」，
剩下的全部交给 executor.py 的容器边界。
"""

from __future__ import annotations

import ast
from dataclasses import dataclass

# 允许导入的模块：纯计算 / 数据处理，不涉及系统调用与网络
ALLOWED_MODULES: frozenset[str] = frozenset(
    {
        "math", "cmath", "statistics", "decimal", "fractions", "random",
        "json", "re", "itertools", "functools", "collections", "heapq",
        "datetime", "calendar", "string", "textwrap", "unicodedata",
        "numpy", "pandas", "scipy", "sympy",
    }
)

# 禁止调用的内置函数（能拿到命名空间 / 执行任意代码 / 打开文件）
FORBIDDEN_BUILTINS: frozenset[str] = frozenset(
    {
        "eval", "exec", "compile", "__import__", "open", "input",
        "globals", "locals", "vars", "getattr", "setattr", "delattr",
        "breakpoint", "help", "memoryview",
    }
)

# 禁止出现的名字（双下划线魔术属性常用于绕过沙箱）
FORBIDDEN_NAMES: frozenset[str] = frozenset(
    {
        "__builtins__", "__loader__", "__spec__", "__class__", "__bases__",
        "__subclasses__", "__globals__", "__code__", "__closure__", "__mro__",
    }
)


@dataclass(frozen=True)
class Violation:
    line: int
    rule: str
    detail: str

    def as_dict(self) -> dict:
        return {"line": self.line, "rule": self.rule, "detail": self.detail}


def _root_module(name: str) -> str:
    return name.split(".", 1)[0]


def check_code(code: str) -> list[Violation]:
    """返回违规列表；空列表表示通过。语法错误也算违规（交回模型去修）。"""
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return [Violation(exc.lineno or 0, "syntax", exc.msg or "syntax error")]

    out: list[Violation] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = _root_module(alias.name)
                if root not in ALLOWED_MODULES:
                    out.append(Violation(node.lineno, "import", f"模块 {root!r} 不在白名单内"))
        elif isinstance(node, ast.ImportFrom):
            root = _root_module(node.module or "")
            if root not in ALLOWED_MODULES:
                out.append(Violation(node.lineno, "import", f"模块 {root!r} 不在白名单内"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in FORBIDDEN_BUILTINS:
                out.append(Violation(node.lineno, "builtin", f"禁止调用 {node.func.id}()"))
        elif isinstance(node, ast.Attribute) and node.attr in FORBIDDEN_NAMES:
            out.append(Violation(node.lineno, "attribute", f"禁止访问 {node.attr}"))
        elif isinstance(node, ast.Name) and node.id in FORBIDDEN_NAMES:
            out.append(Violation(node.lineno, "name", f"禁止使用 {node.id}"))
    return out
