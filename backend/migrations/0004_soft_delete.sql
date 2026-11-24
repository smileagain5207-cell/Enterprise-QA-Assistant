-- 0004_soft_delete：文档软删除（回收站）
--
-- 为什么需要：硬删之后 chunks 与上传原文一起消失，用户误删只能重新上传+重新向量化
-- （花钱且慢）。企业客户对"误删 30 天内可恢复"基本是硬性要求。
--
-- 设计取舍：
--   * 只标记 documents.deleted_at，**不动 chunks**：恢复时秒回，无需重建索引；
--   * 可见性 SQL（acl.visibility_sql）统一在最外层加 deleted_at IS NULL，
--     所以列表、问答检索、引用、去重、管理接口一处改全生效；
--   * 真删（purge）单独一个接口，只有上传者/管理员能调，chunks 由外键 CASCADE 清。

ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_by uuid REFERENCES users(id) ON DELETE SET NULL;

-- 部分索引：回收站通常只占极小比例，只索引非空的那些行
CREATE INDEX IF NOT EXISTS documents_deleted_idx ON documents (deleted_at) WHERE deleted_at IS NOT NULL;
