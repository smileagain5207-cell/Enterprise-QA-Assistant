"""第一级（表达式求值）的用例：能算什么，以及**故意不算什么**。"""

from __future__ import annotations

import pytest

from app.compute.expr import ExpressionRejected, evaluate_expression, looks_like_expression


@pytest.mark.parametrize(
    ("expr", "expected"),
    [
        ("1+2*3", 7),
        ("(128400 + 96000) * 0.06", 13464.0),
        ("10 / 4", 2.5),
        ("10 // 4", 2),
        ("10 % 3", 1),
        ("2 ** 10", 1024),
        ("-3 + 5", 2),
        ("round(310700.5, 2)", 310700.5),
        ("abs(-7)", 7),
        ("min(3, 9, 1)", 1),
        ("max(3, 9, 1)", 9),
        ("128400 * 0.06 + 96000 * 0.06", 13464.0),
    ],
)
def test_arithmetic(expr, expected):
    assert evaluate_expression(expr) == pytest.approx(expected)


@pytest.mark.parametrize(
    "expr",
    [
        "x + 1",                     # 变量
        "DATA['a']",                 # 下标：走容器
        "len([1,2,3])",              # 非白名单函数
        "sum([1,2])",                # 同上（sum 是内置，但这里不做特例）
        "(lambda: 1)()",             # lambda
        "[x for x in range(3)]",     # 推导式
        "(y := 2)",                  # 海象
        "1 if True else 2",          # 条件表达式
        "'abc'",                     # 字符串常量
        "True",                      # 布尔常量
        "9 ** 9 ** 9",               # 指数爆炸
        "1e308 * 1e308",             # 溢出成 inf
        "",
        "(",
    ],
)
def test_rejected_and_should_go_to_sandbox(expr):
    with pytest.raises(ExpressionRejected):
        evaluate_expression(expr)
    assert looks_like_expression(expr) is False


def test_looks_like_expression_true_case():
    assert looks_like_expression("(1+2)*3") is True


def test_too_long_expression_rejected():
    with pytest.raises(ExpressionRejected):
        evaluate_expression("1+" * 1500 + "1")
