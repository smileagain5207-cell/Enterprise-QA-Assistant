-- 0003_answer_feedback：回答点踩/点赞反馈
--
-- 为什么需要：RAG 的调参（top_k / rrf_k / 提示词）必须有反馈数据支撑，
-- 否则只能靠“感觉好一点”。这也是评测集的原始素材来源。
-- 一条消息允许多次反馈（不同用户/多次修订），统计时以最新一条为准。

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
