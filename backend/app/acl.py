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
    """
    return (
        f"({admin_param}::boolean OR {prefix}.uploaded_by = {user_param}::uuid "
        f"OR {prefix}.classification = 1 "
        f"OR ({prefix}.classification = 2 AND {prefix}.department = {dept_param}))"
    )


def can_manage(doc_row: dict, user: dict) -> bool:
    """当前用户是否能改（重建/删除）该文档：owner 或 admin。"""
    if user.get("role") == "admin":
        return True
    return doc_row.get("uploaded_by") and str(doc_row["uploaded_by"]) == str(user["id"])
