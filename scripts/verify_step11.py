"""Step 11（迁移执行器）验证脚本。

跑法：docker compose exec -T api sh -c "cd /app && PYTHONPATH=/app python /tmp/verify_step11.py"
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

import asyncpg

from app.config import settings
from app.migrate import run_migrations, split_statements

FAILED: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  <- {detail}" if detail else ""))
    if not ok:
        FAILED.append(name)


def part_split() -> None:
    print("=== Part A: 语句切分 ===")
    sql = """
    -- 注释不算语句
    CREATE TABLE t1 (id int);
    INSERT INTO t1 VALUES (1);
    """
    stmts = split_statements(sql)
    check("普通多语句切成 2 条", len(stmts) == 2, f"n={len(stmts)}")

    sql2 = "INSERT INTO t1 VALUES ('a;b');\nUPDATE t1 SET id = 2 WHERE id = 1;"
    check("引号内的分号不切", len(split_statements(sql2)) == 2, f"n={len(split_statements(sql2))}")

    sql3 = "DO $$ BEGIN PERFORM 1; END $$;"
    check("$$ 块内的分号不切", len(split_statements(sql3)) == 1, f"n={len(split_statements(sql3))}")


async def part_real() -> None:
    print("=== Part B: 真实迁移 ===")
    pool = await asyncpg.create_pool(dsn=settings.database_url, min_size=1, max_size=2)
    try:
        # 1) 幂等：重复跑应为空
        first = await run_migrations(pool)
        second = await run_migrations(pool)
        check("首次执行不报错", isinstance(first, list), f"applied={first}")
        check("重复执行幂等（无新增）", second == [], f"applied={second}")

        versions = await pool.fetch("SELECT version FROM schema_migrations ORDER BY version")
        names = [r["version"] for r in versions]
        check("记录了 0001_baseline", "0001_baseline" in names, f"versions={names}")
        check("记录了 0002_search_logs", "0002_search_logs" in names, f"versions={names}")

        exists = await pool.fetchval(
            "SELECT count(*) FROM information_schema.tables WHERE table_name = 'search_logs'"
        )
        check("0002 建出了 search_logs 表", exists == 1, f"exists={exists}")

        # 2) 用临时目录验证「新迁移会被执行」+ 回滚
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            (d / "9001_tmp_test.sql").write_text(
                "CREATE TABLE IF NOT EXISTS tmp_migrate_test (id int);\n",
                encoding="utf-8",
            )
            (d / "9001_tmp_test.down.sql").write_text(
                "DROP TABLE IF EXISTS tmp_migrate_test;\n", encoding="utf-8"
            )
            os.environ["MIGRATIONS_DIR"] = str(d)

            applied = await run_migrations(pool)
            check("新迁移被执行", applied == ["9001_tmp_test"], f"applied={applied}")
            e1 = await pool.fetchval(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'tmp_migrate_test'"
            )
            check("新迁移生效（表已建）", e1 == 1, f"exists={e1}")

            down = await run_migrations(pool, direction="down", target="9001_tmp_test")
            check("回滚执行", down == ["9001_tmp_test"], f"down={down}")
            e2 = await pool.fetchval(
                "SELECT count(*) FROM information_schema.tables WHERE table_name = 'tmp_migrate_test'"
            )
            check("回滚生效（表已删）", e2 == 0, f"exists={e2}")
            left = await pool.fetchval(
                "SELECT count(*) FROM schema_migrations WHERE version = '9001_tmp_test'"
            )
            check("回滚后版本记录被删", left == 0, f"left={left}")

    finally:
        await pool.close()


async def main() -> int:
    part_split()
    await part_real()
    print("-" * 50)
    if FAILED:
        print(f"结果：FAILED ({len(FAILED)} 项)：{FAILED}")
        return 1
    print("结果：ALL PASS")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
