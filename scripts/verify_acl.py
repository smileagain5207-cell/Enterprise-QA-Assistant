"""Step 01（文档级 ACL）验证脚本。

在 api 容器内运行：
    docker compose exec -T api sh -c "cd /app && python /tmp/verify_acl.py"

直接复用了后端 `app.acl.visibility_sql`，对同一张 documents 表做可见性矩阵断言，
保证「API 里跑的过滤逻辑」与「这里验证的逻辑」是同一段 SQL。
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid

import asyncpg

from app.acl import visibility_sql
from app.config import settings

RUN_TAG = f"aclverify_{os.getpid()}"
FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    mark = "PASS" if ok else "FAIL"
    print(f"[{mark}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


async def can_see(conn: asyncpg.Connection, user: dict, doc_id: uuid.UUID) -> bool:
    row = await conn.fetchrow(
        f"SELECT d.id FROM documents d WHERE d.id = $1 AND {visibility_sql('$2', '$3', '$4')}",
        doc_id,
        user["role"] == "admin",
        user["id"],
        user.get("department") or "default",
    )
    return row is not None


async def main() -> int:
    conn = await asyncpg.connect(dsn=settings.database_url)

    # ---- 先清掉历史残留（前次运行中途失败会留下数据；且 uploaded_by 是 ON DELETE SET NULL，
    #      必须先删文档再删用户，否则文档会变成“无主”而非被删）----
    await conn.execute(
        "DELETE FROM documents WHERE uploaded_by IN (SELECT id FROM users WHERE email LIKE 'aclverify_%')"
    )
    await conn.execute("DELETE FROM users WHERE email LIKE 'aclverify_%'")

    # ---- 造测试用户：admin(全局) / alice(dept_a) / bob(dept_b) ----
    admin_id = uuid.uuid4()
    alice_id = uuid.uuid4()
    bob_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO users (id, email, display_name, password_hash, role, department)
        VALUES ($1, $2, 'acl-验证管理员', 'x', 'admin', 'default'),
               ($3, $4, 'acl-验证A', 'x', 'user', 'dept_a'),
               ($5, $6, 'acl-验证B', 'x', 'user', 'dept_b')
        ON CONFLICT (email) DO UPDATE SET department = EXCLUDED.department
        """,
        admin_id, f"{RUN_TAG}_admin@test.local",
        alice_id, f"{RUN_TAG}_alice@test.local",
        bob_id, f"{RUN_TAG}_bob@test.local",
    )

    admin = {"id": admin_id, "role": "admin", "department": "default"}
    alice = {"id": alice_id, "role": "user", "department": "dept_a"}
    bob = {"id": bob_id, "role": "user", "department": "dept_b"}

    # ---- 造 5 份文档：覆盖三档可见性 + 跨部门 ----
    docs: dict[str, uuid.UUID] = {}
    for key, (cls, dept, owner) in {
        "public": (1, "dept_a", alice_id),
        "dept_a_internal": (2, "dept_a", alice_id),
        "dept_b_internal": (2, "dept_b", bob_id),
        "alice_private": (3, "dept_a", alice_id),
        "bob_private": (3, "dept_b", bob_id),
    }.items():
        did = uuid.uuid4()
        await conn.execute(
            """
            INSERT INTO documents (id, filename, ext, sha256, stored_path, uploaded_by, department, classification)
            VALUES ($1, $2, 'txt', $3, $4, $5, $6, $7)
            """,
            did, f"{key}.txt", f"sha_{key}", f"/data/uploads/{did}.txt", owner, dept, cls,
        )
        docs[key] = did

    # ---- 可见性矩阵断言 ----
    # admin：全都能看到
    for key, did in docs.items():
        check(f"admin 可见 {key}", await can_see(conn, admin, did))

    # alice（dept_a）：可见 public / dept_a_internal / alice_private，不可见 dept_b 两个
    check("alice 可见 public", await can_see(conn, alice, docs["public"]))
    check("alice 可见 本部门(dept_a)", await can_see(conn, alice, docs["dept_a_internal"]))
    check("alice 可见 自己的私有", await can_see(conn, alice, docs["alice_private"]))
    check("alice 不可见 别部门(dept_b)", not await can_see(conn, alice, docs["dept_b_internal"]))
    check("alice 不可见 别人的私有", not await can_see(conn, alice, docs["bob_private"]))

    # bob（dept_b）：对称
    check("bob 可见 public", await can_see(conn, bob, docs["public"]))
    check("bob 可见 本部门(dept_b)", await can_see(conn, bob, docs["dept_b_internal"]))
    check("bob 可见 自己的私有", await can_see(conn, bob, docs["bob_private"]))
    check("bob 不可见 别部门(dept_a)", not await can_see(conn, bob, docs["dept_a_internal"]))
    check("bob 不可见 别人的私有", not await can_see(conn, bob, docs["alice_private"]))

    # ---- 列表接口同款 SQL：非 admin 的普通用户只能看到自己该看的数量（只统计本次测试文档）----
    # alice 应看到 3 份，bob 应看到 3 份
    test_ids = list(docs.values())
    for user, expected in ((alice, 3), (bob, 3)):
        n = await conn.fetchval(
            f"SELECT count(*) FROM documents d WHERE d.id = ANY($4::uuid[]) AND {visibility_sql('$1', '$2', '$3')}",
            user["role"] == "admin",
            user["id"],
            user.get("department") or "default",
            test_ids,
        )
        check(f"列表统计 {user['department']} 可见数={n}（期望 {expected}）", n == expected)

    # ---- 清理测试数据 ----
    for did in docs.values():
        await conn.execute("DELETE FROM documents WHERE id = $1", did)
    await conn.execute("DELETE FROM users WHERE email LIKE $1", f"{RUN_TAG}_%")
    await conn.close()

    print("-" * 60)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
