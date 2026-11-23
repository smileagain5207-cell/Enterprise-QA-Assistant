"""迁移执行器的语句切分单元测试。"""

from __future__ import annotations

from app.migrate import split_statements


def test_simple_multi_statements() -> None:
    sql = "CREATE TABLE a (id int);\nINSERT INTO a VALUES (1);"
    assert len(split_statements(sql)) == 2


def test_semicolon_inside_string() -> None:
    sql = "INSERT INTO a VALUES ('x;y');\nUPDATE a SET id = 2;"
    stmts = split_statements(sql)
    assert len(stmts) == 2
    assert "'x;y'" in stmts[0]


def test_dollar_quoted_block() -> None:
    sql = "DO $$ BEGIN PERFORM 1; END $$;"
    assert len(split_statements(sql)) == 1


def test_comment_only_ignored() -> None:
    sql = "-- just a comment\n;"
    assert split_statements(sql) == []


def test_trailing_semicolons() -> None:
    assert len(split_statements("SELECT 1;;;")) == 1
