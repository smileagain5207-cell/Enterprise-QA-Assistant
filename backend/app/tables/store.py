"""结构化运价结果的落库与查询。

写：索引流水线在切分之后调用 `save_rate_result()`，把 doc_tables / doc_rate_rows 填好。
读：`query_rates()` 给「聚合类问题」用——合计、按航线取最低价、按有效期筛，
    这些用 SQL 一次算准，不经过向量检索（top-k 必然漏行，实测过一次差 2.3 倍）。
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import date
from typing import Any

from .service import ParseResult

log = logging.getLogger(__name__)


def _as_date(value: Any) -> date | None:
    """ISO 字符串 / date → date。

    schema 里日期是 ISO 字符串（便于 JSON 往返），但 asyncpg 的 date 参数
    必须传 date 对象，传字符串会报 `'str' object has no attribute 'toordinal'`。
    这个坑踩过两次：一次在落库，一次在按有效期过滤。
    """
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        return None


async def save_rate_result(pool, doc_id: uuid.UUID, result: ParseResult) -> int:
    """把解析结果写库；返回写入的表数量。已有数据先删（重建索引时不会重复）。"""
    if not result.tables:
        return 0

    async with pool.acquire() as conn, conn.transaction():
        await conn.execute("DELETE FROM doc_tables WHERE doc_id = $1", doc_id)
        for table in result.tables:
            status = "needs_review" if any(i.level == "error" for i in table.issues) else "parsed"
            table_id = await conn.fetchval(
                """
                INSERT INTO doc_tables
                    (doc_id, sheet, source, template_fp, header_rows, currency, status, issues)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb)
                RETURNING id
                """,
                doc_id,
                table.sheet,
                table.source,
                table.template_fp,
                table.header_rows,
                table.records[0].currency if table.records else None,
                status,
                json.dumps([i.model_dump() for i in table.issues], ensure_ascii=False),
            )

            rows = []
            for idx, rec in enumerate(table.records):
                rows.append(
                    (
                        table_id,
                        idx,
                        rec.carrier,
                        rec.origin,
                        rec.dest,
                        rec.route,
                        rec.currency,
                        _as_date(rec.valid_from),
                        _as_date(rec.valid_to),
                        json.dumps(rec.box_prices, ensure_ascii=False),
                        json.dumps([s.model_dump() for s in rec.surcharges], ensure_ascii=False),
                        json.dumps(rec.remarks, ensure_ascii=False),
                        json.dumps(rec.provenance, ensure_ascii=False),
                        rec.confidence,
                    )
                )
            if rows:
                await conn.executemany(
                    """
                    INSERT INTO doc_rate_rows
                        (table_id, row_idx, carrier, origin, dest, route, currency,
                         valid_from, valid_to, box_prices, surcharges, remarks, provenance, confidence)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11::jsonb,$12::jsonb,$13::jsonb,$14)
                    """,
                    rows,
                )
    total = sum(len(t.records) for t in result.tables)
    log.info("结构化运价落库：%s 张表 / %d 条记录", len(result.tables), total)
    return len(result.tables)


def _decode_json(value: Any, fallback):
    """asyncpg 默认把 jsonb 返回成字符串，这里统一解成 Python 对象。

    不解的话，`row["box_prices"][box]` 会报 TypeError（字符串下标必须是整数），
    而这类错误会被工具的 try 包住变成一个含糊的 query_failed —— 实测踩过。
    """
    if value is None:
        return fallback
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return fallback


async def query_rates(
    pool,
    *,
    doc_ids: list[uuid.UUID] | None = None,
    carrier: str | None = None,
    origin: str | None = None,
    dest: str | None = None,
    box: str | None = None,
    valid_on: str | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    """结构化查询。参数都可选，返回扁平记录（含 provenance，可回指单元格）。"""
    where = ["1=1"]
    args: list[Any] = []

    def add(sql: str, value) -> None:
        args.append(value)
        where.append(sql.format(n=len(args)))

    if doc_ids:
        add("r.table_id IN (SELECT id FROM doc_tables WHERE doc_id = ANY(${n}::uuid[]))", doc_ids)
    if carrier:
        add("upper(r.carrier) = upper(${n})", carrier)
    if origin:
        add("r.origin = ${n}", origin)
    if dest:
        add("r.dest = ${n}", dest)
    if box:
        add("r.box_prices ->> ${n} IS NOT NULL", box)
    if valid_on:
        # asyncpg 的 date 参数必须传 date 对象；传 ISO 字符串会报
        # `'str' object has no attribute 'toordinal'`（与落库那次同类型坑）。
        day = _as_date(valid_on)
        if day is None:
            raise ValueError(f"valid_on 不是合法日期：{valid_on}")
        add(
            "(r.valid_from IS NULL OR r.valid_from <= ${n}::date) "
            "AND (r.valid_to IS NULL OR r.valid_to >= ${n}::date)",
            day,
        )

    args.append(min(max(limit, 1), 1000))
    sql = f"""
        SELECT r.id, r.carrier, r.origin, r.dest, r.route, r.currency,
               r.valid_from, r.valid_to, r.box_prices, r.surcharges, r.remarks,
               r.provenance, r.confidence, t.sheet, t.doc_id, t.status
        FROM doc_rate_rows r
        JOIN doc_tables t ON t.id = r.table_id
        WHERE {' AND '.join(where)}
        ORDER BY r.carrier NULLS LAST, r.origin, r.dest
        LIMIT ${len(args)}
    """
    rows = await pool.fetch(sql, *args)
    out = []
    for r in rows:
        item = dict(r)
        item["box_prices"] = _decode_json(item.get("box_prices"), {})
        item["surcharges"] = _decode_json(item.get("surcharges"), [])
        item["remarks"] = _decode_json(item.get("remarks"), [])
        item["provenance"] = _decode_json(item.get("provenance"), {})
        out.append(item)
    return out


async def aggregate_rates(pool, *, box: str, doc_ids: list[uuid.UUID] | None = None) -> dict:
    """按箱型求和/计数/最低最高价。给「合计多少」这类问题一个确定答案。"""
    where = ["r.box_prices ->> $1 IS NOT NULL"]
    args: list[Any] = [box]
    if doc_ids:
        args.append(doc_ids)
        where.append(
            f"r.table_id IN (SELECT id FROM doc_tables WHERE doc_id = ANY(${len(args)}::uuid[]))"
        )
    sql = f"""
        SELECT count(*) AS n,
               sum((r.box_prices ->> $1)::numeric) AS total,
               min((r.box_prices ->> $1)::numeric) AS min_price,
               max((r.box_prices ->> $1)::numeric) AS max_price
        FROM doc_rate_rows r
        WHERE {' AND '.join(where)}
    """
    row = await pool.fetchrow(sql, *args)
    return dict(row) if row else {}
