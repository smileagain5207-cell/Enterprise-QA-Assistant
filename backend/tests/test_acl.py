"""ACL 可见性规则的单元测试（纯函数，不需要数据库）。"""

from __future__ import annotations

from app.acl import can_manage, visibility_sql


def test_visibility_sql_contains_three_tiers() -> None:
    sql = visibility_sql()
    # 管理员短路
    assert "$1::boolean" in sql
    # 上传者本人
    assert "uploaded_by = $2::uuid" in sql
    # 公开
    assert "classification = 1" in sql
    # 本部门
    assert "classification = 2" in sql and "department = $3" in sql


def test_visibility_sql_custom_placeholders() -> None:
    sql = visibility_sql("$2", "$3", "$4")
    assert "$2::boolean" in sql
    assert "uploaded_by = $3::uuid" in sql
    assert "department = $4" in sql
    # 不能残留默认占位符，否则会和调用方已有参数撞号
    assert "$1::boolean" not in sql


def test_visibility_sql_prefix() -> None:
    assert "d.uploaded_by" in visibility_sql(prefix="d")
    assert "x.uploaded_by" in visibility_sql(prefix="x")


def test_can_manage_owner() -> None:
    owner_id = "11111111-1111-1111-1111-111111111111"
    doc = {"uploaded_by": owner_id}
    assert can_manage(doc, {"id": owner_id, "role": "user"}) is True


def test_can_manage_admin() -> None:
    doc = {"uploaded_by": "22222222-2222-2222-2222-222222222222"}
    assert can_manage(doc, {"id": "33333333-3333-3333-3333-333333333333", "role": "admin"}) is True


def test_can_manage_other_user_denied() -> None:
    doc = {"uploaded_by": "22222222-2222-2222-2222-222222222222"}
    assert can_manage(doc, {"id": "33333333-3333-3333-3333-333333333333", "role": "user"}) is False


def test_can_manage_orphan_doc_denied_for_user() -> None:
    # uploaded_by 为 NULL（原上传者被删除）时，普通用户不可管理，管理员可以
    doc = {"uploaded_by": None}
    assert can_manage(doc, {"id": "33333333-3333-3333-3333-333333333333", "role": "user"}) is False
    assert can_manage(doc, {"id": "33333333-3333-3333-3333-333333333333", "role": "admin"}) is True
