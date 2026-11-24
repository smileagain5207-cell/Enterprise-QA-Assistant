-- 企业知识库 RAG 数据库结构（幂等，每次启动执行）
-- {embedding_dim} 由 Python 侧格式化替换

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS vector;

-- ---------------- 用户 ----------------
CREATE TABLE IF NOT EXISTS users (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email         text NOT NULL UNIQUE,
    display_name  text NOT NULL DEFAULT '',
    password_hash text NOT NULL,
    role          text NOT NULL DEFAULT 'user',   -- user | admin
    department    text NOT NULL DEFAULT 'default', -- 所属部门，用于文档 ACL
    token_version int NOT NULL DEFAULT 0,          -- 递增即失效该用户所有旧 token
    is_active     boolean NOT NULL DEFAULT true,
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- ---------------- 文档 ----------------
CREATE TABLE IF NOT EXISTS documents (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    filename     text NOT NULL,
    ext          text NOT NULL,
    mime         text,
    size_bytes   bigint NOT NULL DEFAULT 0,
    sha256       text NOT NULL,
    stored_path  text NOT NULL,
    status       text NOT NULL DEFAULT 'queued',  -- queued|parsing|chunking|embedding|ready|failed
    stage        text NOT NULL DEFAULT '',
    progress     int  NOT NULL DEFAULT 0,
    error        text,
    attempts     int  NOT NULL DEFAULT 0,
    page_count   int  NOT NULL DEFAULT 0,
    char_count   int  NOT NULL DEFAULT 0,
    chunk_count  int  NOT NULL DEFAULT 0,
    parser       text,
    uploaded_by  uuid REFERENCES users(id) ON DELETE SET NULL,
    department   text NOT NULL DEFAULT 'default',  -- 文档所属部门
    classification int NOT NULL DEFAULT 1,          -- 1公开 2本部门 3仅上传者
    deleted_at   timestamptz,                       -- 非空 = 在回收站（软删除）
    deleted_by   uuid REFERENCES users(id) ON DELETE SET NULL,
    created_at   timestamptz NOT NULL DEFAULT now(),
    updated_at   timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS documents_created_idx ON documents (created_at DESC);
CREATE INDEX IF NOT EXISTS documents_sha_idx ON documents (sha256);
CREATE INDEX IF NOT EXISTS documents_status_idx ON documents (status);

-- 幂等升级：老库补 department / classification 列（新库已由上面的 CREATE TABLE 带上）
ALTER TABLE documents ADD COLUMN IF NOT EXISTS department text NOT NULL DEFAULT 'default';
ALTER TABLE documents ADD COLUMN IF NOT EXISTS classification int NOT NULL DEFAULT 1;
ALTER TABLE users ADD COLUMN IF NOT EXISTS department text NOT NULL DEFAULT 'default';
ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version int NOT NULL DEFAULT 0;
-- 软删除（回收站）：deleted_at 非空即不可见，恢复即置空；chunks 保留，恢复后无需重建索引
ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
ALTER TABLE documents ADD COLUMN IF NOT EXISTS deleted_by uuid REFERENCES users(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS documents_dept_cls_idx ON documents (department, classification);
CREATE INDEX IF NOT EXISTS documents_deleted_idx ON documents (deleted_at) WHERE deleted_at IS NOT NULL;

-- ---------------- 切片 ----------------
CREATE TABLE IF NOT EXISTS chunks (
    id          bigserial PRIMARY KEY,
    doc_id      uuid NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    seq         int  NOT NULL,
    heading     text NOT NULL DEFAULT '',
    content     text NOT NULL,
    content_seg text NOT NULL DEFAULT '',          -- jieba 分词结果，供 tsvector 回退路径使用
    page_from   int,
    page_to     int,
    embedding   vector({embedding_dim}) NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS chunks_doc_idx ON chunks (doc_id, seq);
CREATE INDEX IF NOT EXISTS chunks_fts_idx ON chunks USING gin (to_tsvector('simple', content_seg));
CREATE INDEX IF NOT EXISTS chunks_embedding_idx ON chunks
    USING hnsw (embedding vector_cosine_ops) WITH (m = 16, ef_construction = 100);

-- ---------------- 审计日志 ----------------
-- 记录“谁在什么时间对什么做了什么”（登录、上传、删除、问答等），
-- 等保 / ISO 27001 要求的可追溯性基础。app 层写入，不靠触发器，
-- 因为需要记录业务语义（action）与发起者（user_email）。
CREATE TABLE IF NOT EXISTS audit_logs (
    id          bigserial PRIMARY KEY,
    created_at  timestamptz NOT NULL DEFAULT now(),
    actor_id    uuid REFERENCES users(id) ON DELETE SET NULL,
    actor_email text NOT NULL DEFAULT '',
    action      text NOT NULL,                  -- login / login_failed / logout / upload / delete / reindex / chat / user_create / password_change
    target_type text NOT NULL DEFAULT '',       -- document | user | conversation | ''
    target_id   text NOT NULL DEFAULT '',
    detail      jsonb NOT NULL DEFAULT '{{}}'::jsonb,
    ip          text NOT NULL DEFAULT '',
    request_id  text NOT NULL DEFAULT '',
    ok          boolean NOT NULL DEFAULT true
);

CREATE INDEX IF NOT EXISTS audit_logs_created_idx ON audit_logs (created_at DESC);
CREATE INDEX IF NOT EXISTS audit_logs_actor_idx ON audit_logs (actor_id, created_at DESC);
CREATE INDEX IF NOT EXISTS audit_logs_action_idx ON audit_logs (action, created_at DESC);

-- ---------------- 会话 / 消息 ----------------
CREATE TABLE IF NOT EXISTS conversations (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid REFERENCES users(id) ON DELETE CASCADE,
    title      text NOT NULL DEFAULT '新对话',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS conversations_user_idx ON conversations (user_id, updated_at DESC);

CREATE TABLE IF NOT EXISTS messages (
    id              bigserial PRIMARY KEY,
    conversation_id uuid NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    role            text NOT NULL,                  -- user | assistant
    content         text NOT NULL,
    citations       jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS messages_conv_idx ON messages (conversation_id, id);

-- ---------------- LLM 用量 / 成本 ----------------
-- 必须放在 conversations 之后：外键要引用已存在的表。
-- 企业必须能按用户/时间算钱，否则无法定价与预算。
CREATE TABLE IF NOT EXISTS llm_usage (
    id                bigserial PRIMARY KEY,
    created_at        timestamptz NOT NULL DEFAULT now(),
    user_id           uuid REFERENCES users(id) ON DELETE SET NULL,
    conversation_id   uuid REFERENCES conversations(id) ON DELETE SET NULL,
    model             text NOT NULL DEFAULT '',
    prompt_tokens     int NOT NULL DEFAULT 0,
    completion_tokens int NOT NULL DEFAULT 0,
    total_tokens      int NOT NULL DEFAULT 0,
    cost              numeric(14, 6) NOT NULL DEFAULT 0,
    currency          text NOT NULL DEFAULT 'CNY',
    request_id        text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS llm_usage_created_idx ON llm_usage (created_at DESC);
CREATE INDEX IF NOT EXISTS llm_usage_user_idx ON llm_usage (user_id, created_at DESC);

-- ---------------- 检索日志 ----------------
-- 与 migrations/0002_search_logs.sql 保持一致（全新库走这里，存量库走迁移）。
-- 只记检索侧指标，不记问题原文（隐私）。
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

-- ---------------- 回答反馈（点赞/点踩） ----------------
-- 与 migrations/0003_answer_feedback.sql 保持一致。
-- RAG 调参（top_k / rrf_k / 提示词）靠它提供依据，也是评测集的原始素材。
CREATE TABLE IF NOT EXISTS answer_feedback (
    id              bigserial PRIMARY KEY,
    created_at      timestamptz NOT NULL DEFAULT now(),
    message_id      bigint REFERENCES messages(id) ON DELETE CASCADE,
    conversation_id uuid REFERENCES conversations(id) ON DELETE CASCADE,
    user_id         uuid REFERENCES users(id) ON DELETE SET NULL,
    rating          smallint NOT NULL,              -- 1 = 有用, -1 = 没用
    comment         text NOT NULL DEFAULT '',
    citation_ok     boolean,
    request_id      text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS answer_feedback_msg_idx ON answer_feedback (message_id, created_at DESC);
CREATE INDEX IF NOT EXISTS answer_feedback_rating_idx ON answer_feedback (rating, created_at DESC);
