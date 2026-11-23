"""轻量迁移执行器（替代 Alembic）。

为什么不用 Alembic：
  * 本项目**全程手写 SQL、没有 ORM**（这是刻意选择），引入 Alembic 会连带
    拖进 SQLAlchemy 与同步驱动，只为执行几条 ALTER，性价比低；
  * 需要的能力只有三件：版本记录、按顺序只跑一次、可回滚。

约定（写进文档，后续所有 DDL 都按这个走）：
  1. `migrations/NNNN_name.sql` —— 升级脚本（只写 DDL）；
  2. `migrations/NNNN_name.down.sql` —— 可选回滚脚本；
  3. 同一变更**同时**写进 `app/schema.sql`（用 IF NOT EXISTS 保持幂等），
     这样全新部署一次建表，存量部署靠迁移文件增量升级，两边最终一致。
  4. 版本号就是文件名主干（`0002_add_xxx`），按字符串排序执行。
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

import asyncpg

log = logging.getLogger(__name__)

DEFAULT_DIR = Path(__file__).resolve().parent.parent / "migrations"


def migrations_dir() -> Path:
    return Path(os.getenv("MIGRATIONS_DIR") or DEFAULT_DIR)


_SINGLE_QUOTE = re.compile(r"'(?:[^']|'')*'", re.S)
_DOLLAR = re.compile(r"\$\$.*?\$\$", re.S)


def split_statements(sql: str) -> list[str]:
    """按分号切语句（跳过单引号字面量与 $$...$$ 块内的分号）。

    asyncpg 的 execute() 走扩展协议，一次只能执行一条语句，
    所以多语句脚本必须先切开。这也是本迁移器的已知限制：
    不要在迁移里写 DO $$ ... $$ 之外的过程式代码块嵌套。
    """
    # 先把受保护片段替换成占位符，切分后再还原
    protected: list[str] = []

    def _stash(m: re.Match[str]) -> str:
        protected.append(m.group(0))
        return f"\x00{len(protected) - 1}\x00"

    tmp = _DOLLAR.sub(_stash, sql)
    tmp = _SINGLE_QUOTE.sub(_stash, tmp)

    parts = [p.strip() for p in tmp.split(";")]
    out: list[str] = []
    for p in parts:
        if not p:
            continue
        for i, original in enumerate(protected):
            p = p.replace(f"\x00{i}\x00", original)
        # 去掉纯注释语句
        meaningful = "\n".join(
            line for line in p.splitlines() if not line.strip().startswith("--")
        ).strip()
        if meaningful:
            out.append(p)
    return out


async def applied_versions(pool: asyncpg.Pool) -> set[str]:
    rows = await pool.fetch("SELECT version FROM schema_migrations")
    return {r["version"] for r in rows}


async def run_migrations(pool: asyncpg.Pool, *, direction: str = "up", target: str | None = None) -> list[str]:
    """执行未应用的迁移；direction='down' 时按倒序回滚（需 .down.sql 存在）。"""
    await pool.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    text PRIMARY KEY,
            applied_at timestamptz NOT NULL DEFAULT now()
        )
        """
    )

    directory = migrations_dir()
    if not directory.exists():
        log.warning("迁移目录不存在，跳过：%s", directory)
        return []

    if direction == "down":
        files = sorted(directory.glob("*.down.sql"), reverse=True)
        targets = [f for f in files if target is None or f.name.startswith(target)]
        done: list[str] = []
        for f in targets:
            version = f.name[: -len(".down.sql")]
            applied = await applied_versions(pool)
            if version not in applied:
                continue
            async with pool.acquire() as conn:
                async with conn.transaction():
                    for stmt in split_statements(f.read_text(encoding="utf-8")):
                        await conn.execute(stmt)
                    await conn.execute("DELETE FROM schema_migrations WHERE version = $1", version)
            log.info("已回滚迁移：%s", version)
            done.append(version)
            if target:
                break
        return done

    files = sorted(p for p in directory.glob("*.sql") if not p.name.endswith(".down.sql"))
    applied = await applied_versions(pool)
    done = []
    for f in files:
        version = f.stem
        if version in applied:
            continue
        sql = f.read_text(encoding="utf-8")
        async with pool.acquire() as conn:
            async with conn.transaction():
                for stmt in split_statements(sql):
                    await conn.execute(stmt)
                await conn.execute("INSERT INTO schema_migrations (version) VALUES ($1)", version)
        log.info("已应用迁移：%s", version)
        done.append(version)
    return done
