-- 在Day9两张会话表之后执行。仅增加停止原因与主动结束记录，保留所有原始轮次。
BEGIN;
ALTER TABLE ai16_diagnosis.session ADD COLUMN IF NOT EXISTS stop_reason varchar(40);
ALTER TABLE ai16_diagnosis.session ADD COLUMN IF NOT EXISTS handoff_ciphertext bytea;
-- 历史报告没有统一原因码，不能根据中文猜危险/轮数。保留原报告理由，单独标记历史人工记录。
UPDATE ai16_diagnosis.session SET stop_reason = CASE status
    WHEN 'NEEDS_MANUAL' THEN 'LEGACY_MANUAL'
    WHEN 'NO_GUIDE' THEN 'NO_GUIDE'
    WHEN 'UNKNOWN' THEN 'OUTCOME_UNKNOWN'
    WHEN 'FAILED' THEN 'EXECUTION_FAILED'
    WHEN 'STALE' THEN 'BASIS_CHANGED'
END WHERE stop_reason IS NULL AND status NOT IN ('PROCESSING', 'WAITING_FEEDBACK');
COMMENT ON COLUMN ai16_diagnosis.session.stop_reason IS
    '停止自动排查的原因；客户连续未知NO_NEW_INFORMATION与执行结果未明OUTCOME_UNKNOWN不同';
COMMENT ON COLUMN ai16_diagnosis.session.handoff_ciphertext IS
    '本人主动结束的请求编号、输入摘要、原版本、理由及确认时间密文；不代表Java已经派工';
COMMIT;
