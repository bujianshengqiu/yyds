-- 每次核查固定一份 Java 确认的资料范围。密文只属于本次 run，跨任务不能回放。
BEGIN;
SET LOCAL search_path TO qh_investigation;
CREATE TABLE IF NOT EXISTS knowledge_run_scope (
    run_id uuid PRIMARY KEY REFERENCES run(run_id),
    scope_hash text NOT NULL CHECK(scope_hash ~ '^[0-9a-f]{64}$'),
    manifest_ciphertext bytea NOT NULL
);
COMMENT ON TABLE knowledge_run_scope IS '本次案件核查首次取得的知识许可，恢复任务时仍使用同一批文档版本';
COMMENT ON COLUMN knowledge_run_scope.run_id IS '案件调查编号，与任务一对一关联';
COMMENT ON COLUMN knowledge_run_scope.scope_hash IS 'Java 为当前授权清单计算的摘要，回看和发布前再次确认';
COMMENT ON COLUMN knowledge_run_scope.manifest_ciphertext IS '已加密的已发布文档版本、构建编号及其摘要清单';
COMMIT;
