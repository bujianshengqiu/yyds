-- 在相同业务数据库内执行。结构对应项目锁定的 langgraph-checkpoint-postgres 3.2.1。
BEGIN;
CREATE SCHEMA IF NOT EXISTS qh_investigation;
SET LOCAL search_path TO qh_investigation;

CREATE TABLE IF NOT EXISTS checkpoint_migrations (v integer PRIMARY KEY);
CREATE TABLE IF NOT EXISTS checkpoints (
    thread_id text NOT NULL, checkpoint_ns text NOT NULL DEFAULT '', checkpoint_id text NOT NULL,
    parent_checkpoint_id text, type text, checkpoint jsonb NOT NULL, metadata jsonb NOT NULL DEFAULT '{}',
    PRIMARY KEY(thread_id, checkpoint_ns, checkpoint_id)
);
CREATE TABLE IF NOT EXISTS checkpoint_blobs (
    thread_id text NOT NULL, checkpoint_ns text NOT NULL DEFAULT '', channel text NOT NULL,
    version text NOT NULL, type text NOT NULL, blob bytea,
    PRIMARY KEY(thread_id, checkpoint_ns, channel, version)
);
CREATE TABLE IF NOT EXISTS checkpoint_writes (
    thread_id text NOT NULL, checkpoint_ns text NOT NULL DEFAULT '', checkpoint_id text NOT NULL,
    task_id text NOT NULL, idx integer NOT NULL, channel text NOT NULL, type text, blob bytea NOT NULL,
    task_path text NOT NULL DEFAULT '', PRIMARY KEY(thread_id, checkpoint_ns, checkpoint_id, task_id, idx)
);
CREATE INDEX IF NOT EXISTS checkpoints_thread_id_idx ON checkpoints(thread_id);
CREATE INDEX IF NOT EXISTS checkpoint_blobs_thread_id_idx ON checkpoint_blobs(thread_id);
CREATE INDEX IF NOT EXISTS checkpoint_writes_thread_id_idx ON checkpoint_writes(thread_id);
INSERT INTO checkpoint_migrations(v) SELECT i FROM generate_series(0,9) AS i ON CONFLICT DO NOTHING;
COMMENT ON TABLE checkpoints IS '框架记录流程位置。机密事实、聊天历史通过加密通道存储。';
COMMENT ON TABLE checkpoint_blobs IS '每个案件调查通道的已序列化状态，复杂通道使用加密序列化。';
COMMENT ON TABLE checkpoint_writes IS '同一图节点完成后、父图提交前的待合并写入。';
COMMIT;
