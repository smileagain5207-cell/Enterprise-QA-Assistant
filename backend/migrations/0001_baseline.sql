-- 0001_baseline：基线标记
--
-- 初始结构由 app/schema.sql 幂等创建（CREATE TABLE IF NOT EXISTS），
-- 这里不重复写 DDL，只作为迁移链的起点：
--   全新库   → schema.sql 建好结构，本迁移仅记录版本
--   存量库   → 同上（schema.sql 幂等），本迁移仅记录版本
-- 之后的变更一律写成 0002_xxx.sql（同时在 schema.sql 里补一份等价的 IF NOT EXISTS）。

CREATE TABLE IF NOT EXISTS schema_migrations_baseline_marker (
    id   int PRIMARY KEY DEFAULT 1,
    note text NOT NULL DEFAULT 'baseline'
);

INSERT INTO schema_migrations_baseline_marker (id, note)
VALUES (1, 'baseline')
ON CONFLICT (id) DO NOTHING;

DROP TABLE IF EXISTS schema_migrations_baseline_marker;
