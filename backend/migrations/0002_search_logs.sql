-- 0002_search_logs：记录每次检索的命中情况，用于离线评测与调参
--
-- 为什么需要：现在调 TOP_K / RRF_K 只能靠感觉；有了检索日志，
-- 才能算“零命中率”“平均命中数”，也是 P1 评测集的前置数据。
-- 注意：只记检索侧指标，不记用户问题原文（隐私），
-- 问题原文在 messages 表里已有，按 conversation_id 关联即可。

CREATE TABLE IF NOT EXISTS search_logs (
    id             bigserial PRIMARY KEY,
    created_at     timestamptz NOT NULL DEFAULT now(),
    user_id        uuid REFERENCES users(id) ON DELETE SET NULL,
    conversation_id uuid REFERENCES conversations(id) ON DELETE SET NULL,
    query_chars    int NOT NULL DEFAULT 0,
    bm25_hits      int NOT NULL DEFAULT 0,
    vector_hits    int NOT NULL DEFAULT 0,
    fused_hits     int NOT NULL DEFAULT 0,
    top_k_final    int NOT NULL DEFAULT 0,
    duration_ms    int NOT NULL DEFAULT 0,
    request_id     text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS search_logs_created_idx ON search_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS search_logs_conv_idx ON search_logs (conversation_id, created_at DESC);
