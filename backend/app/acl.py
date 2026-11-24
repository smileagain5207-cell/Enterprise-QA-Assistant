"""文档级 ACL：可见性判断与权限校验。

三档可见性（classification）：
  1 = 全公司公开（default，老数据也按此处理）
  2 = 本部门可见
  3 = 仅上传者 + 管理员

users.department 决定"部门"归属。
"""

from __future__ import annotations


def visibility_sql(admin_param: str = "$1", user_param: str = "$2", dept_param: str = "$3", prefix: str = "d") -> str:
    """返回一段可直接嵌入 WHERE 的 SQL 片段，判断当前用户是否能看见该文档。

    调用方要保证占位符顺序与后续参数对齐。

    注意两点：
    1. 回收站（软删除）的文档一律不可见：`deleted_at IS NULL` 写在最外层，
       一处修改同时覆盖列表、问答检索、引用、去重、管理接口。
    2. 不是简单拼字符串——回收站过滤不可被调用方关掉，所以不给开关。
    """
    return (
        f"({prefix}.deleted_at IS NULL AND ("
        f"{admin_param}::boolean OR {prefix}.uploaded_by = {user_param}::uuid "
        f"OR {prefix}.classification = 1 "
        f"OR ({prefix}.classification = 2 AND {prefix}.department = {dept_param})))"
    )


def can_manage(doc_row: dict, user: dict) -> bool:
    """当前用户是否能改（重建/删除）该文档：owner 或 admin。

    注意：`uploaded_by` 是 ON DELETE SET NULL，原上传者被删后为 NULL，
    此时必须稳定返回 False（早期写法 `x and ...` 会返回 None，
    而 DocumentOut.can_manage 是 bool 字段，None 会让 pydantic 校验报错）。
    """
    if user.get("role") == "admin":
        return True
    owner = doc_row.get("uploaded_by")
    return bool(owner) and str(owner) == str(user.get("id"))
