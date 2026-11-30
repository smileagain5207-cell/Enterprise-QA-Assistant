"""第一级：纯算术表达式求值（不起容器）。

为什么单独做这一级：
    文档问答里「这几项加起来多少 / 按这个公式算一下」占绝大多数，它们只需要四则运算和取整，
    完全可以进程内求值。把这些请求也丢进容器，是拿 0.5 秒和一次容器创建去换一个不存在的安全性。

安全边界：
    AST 白名单，只允许：数字常量、+ - * / // % **、一元正负、括号、以及 round/abs/min/max 四个纯函数。
    出现任何其他节点（变量、属性、下标、函数调用清单外、推导式、lambda、海象……）一律拒绝，
    由调用方降级到第二级（容器）。

    注意：即便这里放过了什么，第二级仍然在容器里跑，所以本模块的判断失误不会变成安全事故。
"""

from __future__ import annotations

import ast
import math
import operator
from collections.abc import Callable

MAX_EXPRESSION_CHARS = 2000
MAX_RESULT_DIGITS = 40          # 防 9**9**9 这类指数爆炸把进程算死


class ExpressionRejected(ValueError):
    """不是纯算术表达式，应降级到容器执行。"""


_BIN_OPS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}

_UNARY_OPS: dict[type[ast.unaryop], Callable[[float], float]] = {
    ast.UAdd: operator.pos,
    ast.USub: operator.neg,
}

_FUNCS: dict[str, Callable[..., float]] = {
    "round": round,
    "abs": abs,
    "min": min,
    "max": max,
}


def _eval(node: ast.AST, depth: int = 0) -> float:
    if depth > 40:
        raise ExpressionRejected("表达式嵌套过深")
    if isinstance(node, ast.Expression):
        return _eval(node.body, depth + 1)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
            raise ExpressionRejected("只允许数字常量")
        return node.value
    if isinstance(node, ast.BinOp):
        op = _BIN_OPS.get(type(node.op))
        if op is None:
            raise ExpressionRejected(f"不支持的运算符 {type(node.op).__name__}")
        left, right = _eval(node.left, depth + 1), _eval(node.right, depth + 1)
        if isinstance(node.op, ast.Pow) and abs(right) > 128:
            raise ExpressionRejected("指数过大")
        return op(left, right)
    if isinstance(node, ast.UnaryOp):
        op = _UNARY_OPS.get(type(node.op))
        if op is None:
            raise ExpressionRejected("不支持的一元运算")
        return op(_eval(node.operand, depth + 1))
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name) or node.func.id not in _FUNCS:
            raise ExpressionRejected("只允许 round / abs / min / max")
        if node.keywords:
            raise ExpressionRejected("不接受关键字参数")
        args = [_eval(a, depth + 1) for a in node.args]
        return _FUNCS[node.func.id](*args)
    raise ExpressionRejected(f"不支持的语法节点 {type(node).__name__}")


def evaluate_expression(expression: str) -> float:
    """求值纯算术表达式；不是纯算术就抛 ExpressionRejected。"""
    text = (expression or "").strip()
    if not text:
        raise ExpressionRejected("空表达式")
    if len(text) > MAX_EXPRESSION_CHARS:
        raise ExpressionRejected("表达式过长")
    try:
        tree = ast.parse(text, mode="eval")
    except SyntaxError as exc:
        raise ExpressionRejected(f"语法错误：{exc.msg}") from exc

    value = _eval(tree)
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            raise ExpressionRejected("结果不是有限数")
    if isinstance(value, int) and len(str(abs(value))) > MAX_RESULT_DIGITS:
        raise ExpressionRejected("结果位数过多")
    return value


def looks_like_expression(text: str) -> bool:
    """不改状态地判断能否走第一级（供 service 决定是否起容器）。"""
    try:
        evaluate_expression(text)
    except ExpressionRejected:
        return False
    return True
