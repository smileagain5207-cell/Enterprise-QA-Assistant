-- 0004_soft_delete.down：回滚软删除
--
-- 注意：如果回收站里还有文档，回滚会让它们重新变为可见（deleted_at 列被删）。
-- 生产执行前先把回收站清空或确认无需保留。

DROP INDEX IF EXISTS documents_deleted_idx;
ALTER TABLE documents DROP COLUMN IF EXISTS deleted_by;
ALTER TABLE documents DROP COLUMN IF EXISTS deleted_at;
