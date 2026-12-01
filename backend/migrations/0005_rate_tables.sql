-- 0005_rate_tables：运价表格的结构化落地
--
-- 为什么需要：chunks 是「文本片段」，聚合类问题（合计、按部门/航线排名、有效期筛选）
-- 靠 top-k 检索必然漏行；表格必须按「行 + 字段」存下来，才能用 SQL 算准。
--
-- 设计取舍：
--   * 两层表（doc_tables / doc_rate_rows）：一张逻辑表可能来自一个 sheet，也可能来自
--     PDF 的一页，聚合时按 doc 或 table 都方便；
--   * box_prices 用 jsonb 而不是 20GP/40GP/40HQ 三个列：箱型在不同船司差别很大
--     （20RF/40OT/45HQ），列固定就会一直改表；
--   * provenance 存成 jsonb，字段路径 → 原单元格坐标（"box_prices.40HQ": "F4"），
--     这是与「文档级 RAG」最关键的区别：任何一个价格都能被点回原始单元格；
--   * status=needs_review 的行仍然入库，但带 issues，前端/接口据此提示人工复核，
--     不阻断查询，也绝不假装干净。

CREATE TABLE IF NOT EXISTS doc_tables (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    doc_id       uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    sheet        text NOT NULL,
    source       text NOT NULL DEFAULT 'xlsx',      -- xlsx | pdf | image
    template_fp  text NOT NULL,
    header_rows  int  NOT NULL DEFAULT 0,
    currency     text,
    status       text NOT NULL DEFAULT 'parsed',    -- parsed | needs_review
    issues       jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS doc_tables_doc_idx ON doc_tables (doc_id);
CREATE INDEX IF NOT EXISTS doc_tables_fp_idx ON doc_tables (template_fp);

CREATE TABLE IF NOT EXISTS doc_rate_rows (
    id          bigserial PRIMARY KEY,
    table_id    uuid NOT NULL REFERENCES doc_tables(id) ON DELETE CASCADE,
    row_idx     int  NOT NULL,
    carrier     text,
    origin      text,
    dest        text,
    route       text,
    currency    text,
    valid_from  date,
    valid_to    date,
    box_prices  jsonb NOT NULL DEFAULT '{}'::jsonb,   -- {"20GP":1850,"40HQ":2350}
    surcharges  jsonb NOT NULL DEFAULT '[]'::jsonb,
    remarks     jsonb NOT NULL DEFAULT '[]'::jsonb,
    provenance  jsonb NOT NULL DEFAULT '{}'::jsonb,
    confidence  real  NOT NULL DEFAULT 1.0
);

CREATE INDEX IF NOT EXISTS doc_rate_rows_table_idx ON doc_rate_rows (table_id);
CREATE INDEX IF NOT EXISTS doc_rate_rows_route_idx ON doc_rate_rows (carrier, origin, dest);
CREATE INDEX IF NOT EXISTS doc_rate_rows_valid_idx ON doc_rate_rows (valid_from, valid_to);
-- 按箱型取价：jsonb 上的表达式索引，比全表扫快
CREATE INDEX IF NOT EXISTS doc_rate_rows_20gp_idx ON doc_rate_rows (((box_prices ->> '20GP')::numeric));
