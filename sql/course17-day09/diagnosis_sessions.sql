-- 在现有AI数据库执行；仅新增诊断会话，不修改Java业务事实和Day7后台任务表。
BEGIN;
CREATE SCHEMA IF NOT EXISTS ai16_diagnosis;
CREATE TABLE IF NOT EXISTS ai16_diagnosis.session (
    session_id uuid PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    company_id varchar(64) NOT NULL,
    actor_id varchar(64) NOT NULL,
    case_id varchar(64) NOT NULL,
    request_id uuid NOT NULL,
    request_hash varchar(64) NOT NULL,
    note_ciphertext bytea NOT NULL,
    status varchar(24) NOT NULL CHECK (status IN
        ('PROCESSING','WAITING_FEEDBACK','NEEDS_MANUAL','NO_GUIDE','FAILED','UNKNOWN','STALE')),
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    basis_hash varchar(64),
    knowledge_scope_hash varchar(64),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (tenant_id, company_id, actor_id, request_id)
);
CREATE TABLE IF NOT EXISTS ai16_diagnosis.turn (
    turn_id uuid PRIMARY KEY,
    session_id uuid NOT NULL REFERENCES ai16_diagnosis.session(session_id),
    turn_no integer NOT NULL CHECK (turn_no BETWEEN 1 AND 4),
    request_id uuid NOT NULL,
    request_hash varchar(64) NOT NULL,
    run_id uuid NOT NULL UNIQUE,
    status varchar(16) NOT NULL CHECK (status IN ('RUNNING','SUCCEEDED','FAILED','UNKNOWN')),
    question_id uuid,
    feedback_ciphertext bytea,
    result_ciphertext bytea,
    audit_ciphertext bytea,
    error_code varchar(64),
    deadline_at timestamptz NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (session_id, turn_no),
    UNIQUE (session_id, request_id),
    CHECK (status <> 'SUCCEEDED' OR (result_ciphertext IS NOT NULL AND audit_ciphertext IS NOT NULL)),
    CHECK ((status = 'RUNNING' AND finished_at IS NULL) OR (status <> 'RUNNING' AND finished_at IS NOT NULL))
);
COMMENT ON SCHEMA ai16_diagnosis IS '第九天诊断会话；保存客服转述和AI草稿，不保存正式维修结论';
COMMENT ON TABLE ai16_diagnosis.session IS '本人单案件诊断会话；当前状态和并发版本';
COMMENT ON TABLE ai16_diagnosis.turn IS '逐轮输入与核验结果；原记录保留，不用新反馈覆盖上一轮';
COMMENT ON COLUMN ai16_diagnosis.session.session_id IS '诊断会话编号，跨轮次不变';
COMMENT ON COLUMN ai16_diagnosis.session.tenant_id IS 'IAM确认的租户编号';
COMMENT ON COLUMN ai16_diagnosis.session.company_id IS 'IAM确认的当前公司编号';
COMMENT ON COLUMN ai16_diagnosis.session.actor_id IS '发起员工编号；仅本人读取和继续';
COMMENT ON COLUMN ai16_diagnosis.session.case_id IS 'Java中可信售后案件编号';
COMMENT ON COLUMN ai16_diagnosis.session.request_id IS '首次请求幂等编号，丢回执后按原编号查询';
COMMENT ON COLUMN ai16_diagnosis.session.request_hash IS '首次固定输入摘要；同编号不同内容拒绝';
COMMENT ON COLUMN ai16_diagnosis.session.note_ciphertext IS '首次客服补充现象的AES认证密文';
COMMENT ON COLUMN ai16_diagnosis.session.status IS '会话当前状态；WAITING_FEEDBACK才可提交下一轮';
COMMENT ON COLUMN ai16_diagnosis.session.version IS '每轮完成或终止时增加的并发版本；不是模型轮数';
COMMENT ON COLUMN ai16_diagnosis.session.basis_hash IS '首轮Java业务依据摘要；后续变化需要新开会话';
COMMENT ON COLUMN ai16_diagnosis.session.knowledge_scope_hash IS '首轮完整知识范围摘要；资料变更时禁止继续旧依据';
COMMENT ON COLUMN ai16_diagnosis.session.created_at IS '创建会话的真实时间';
COMMENT ON COLUMN ai16_diagnosis.session.updated_at IS '最后受理或完成轮次的真实时间';
COMMENT ON COLUMN ai16_diagnosis.turn.turn_id IS '轮次记录主键';
COMMENT ON COLUMN ai16_diagnosis.turn.session_id IS '所属诊断会话';
COMMENT ON COLUMN ai16_diagnosis.turn.turn_no IS '本次轮次序号，首轮为1，最多4轮';
COMMENT ON COLUMN ai16_diagnosis.turn.request_id IS '本轮提交幂等编号，相同输入重试不重调模型';
COMMENT ON COLUMN ai16_diagnosis.turn.request_hash IS '本轮固定输入摘要';
COMMENT ON COLUMN ai16_diagnosis.turn.run_id IS '本轮Java只读授权运行号；不保存JWT或grant凭据';
COMMENT ON COLUMN ai16_diagnosis.turn.status IS 'RUNNING执行中、SUCCEEDED已完成、FAILED明确失败、UNKNOWN结果未明';
COMMENT ON COLUMN ai16_diagnosis.turn.question_id IS '本轮新提出的问题编号，下轮反馈必须回答它';
COMMENT ON COLUMN ai16_diagnosis.turn.feedback_ciphertext IS '本轮对上一问的反馈密文；含核实时间、未知状态与问题编号';
COMMENT ON COLUMN ai16_diagnosis.turn.result_ciphertext IS '核验后的本轮报告、原文和检索轨迹密文';
COMMENT ON COLUMN ai16_diagnosis.turn.audit_ciphertext IS '本轮依据摘要及引用版本定位密文，用于重新核验历史查看权';
COMMENT ON COLUMN ai16_diagnosis.turn.error_code IS '失败或结果未明原因，不记录异常正文或密钥';
COMMENT ON COLUMN ai16_diagnosis.turn.deadline_at IS '本轮有限完成期限；超时转UNKNOWN，迟到结果禁止覆盖';
COMMENT ON COLUMN ai16_diagnosis.turn.created_at IS '本轮受理时间';
COMMENT ON COLUMN ai16_diagnosis.turn.finished_at IS '本轮完成或终止时间';
COMMIT;
