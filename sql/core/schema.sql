-- 在 AI 的 PostgreSQL 数据库中执行。qh_investigation 保存案件核查的任务、调用记录和证据，API 与 Worker 共用这组表。
BEGIN;
CREATE SCHEMA IF NOT EXISTS qh_investigation;
SET LOCAL search_path TO qh_investigation;

CREATE TABLE IF NOT EXISTS run (
    run_id uuid PRIMARY KEY,
    tenant_id varchar(64) NOT NULL, company_id varchar(64) NOT NULL, actor_id varchar(64) NOT NULL,
    case_id varchar(64) NOT NULL, agent_type varchar(32) NOT NULL DEFAULT 'CASE_BRIEF',
    request_id uuid NOT NULL, request_hash varchar(64) NOT NULL, question_ciphertext bytea NOT NULL,
    profile varchar(64) NOT NULL DEFAULT 'CASE_BRIEF_V1', graph_version varchar(64) NOT NULL,
    prompt_version varchar(64) NOT NULL, model_config jsonb NOT NULL,
    status varchar(24) NOT NULL CHECK (status IN
        ('AUTHORIZING','QUEUED','RUNNING','WAIT_AUTH','WAIT_MANUAL','FAILED','SUCCEEDED','STALE')),
    version bigint NOT NULL DEFAULT 1, execution_epoch bigint NOT NULL DEFAULT 0,
    grant_ciphertext bytea, grant_generation bigint NOT NULL DEFAULT 0, grant_expires_at timestamptz,
    worker_id varchar(128), lease_expires_at timestamptz, heartbeat_at timestamptz,
    active_started_at timestamptz, max_active_ms bigint NOT NULL, active_ms bigint NOT NULL DEFAULT 0,
    max_model_calls int NOT NULL, max_tool_calls int NOT NULL, max_tokens int NOT NULL,
    model_call_count int NOT NULL DEFAULT 0, tool_call_count int NOT NULL DEFAULT 0,
    used_tokens bigint NOT NULL DEFAULT 0, reserved_tokens bigint NOT NULL DEFAULT 0,
    retry_count int NOT NULL DEFAULT 0, basis_hash varchar(80), report_ciphertext bytea,
    report_observed_at timestamptz, last_error_code varchar(64), trace_id varchar(128) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz, UNIQUE(tenant_id,company_id,actor_id,request_id),
    CHECK (status <> 'SUCCEEDED' OR report_ciphertext IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS ix_ai16_queue ON run(status,created_at);
CREATE INDEX IF NOT EXISTS ix_ai16_owner ON run(tenant_id,company_id,actor_id,created_at DESC);

CREATE TABLE IF NOT EXISTS command_receipt (
    run_id uuid PRIMARY KEY REFERENCES run, request_id uuid NOT NULL UNIQUE,
    status text NOT NULL CHECK (status IN ('PENDING','UNKNOWN','SUCCEEDED','FAILED')),
    error_code varchar(64), completed_at timestamptz
);
-- 模型与工具共用一次外发账本。先提交 SENT，再发网络请求；成功响应可按 operation_id 回放。
CREATE TABLE IF NOT EXISTS attempt (
    attempt_id uuid PRIMARY KEY, run_id uuid NOT NULL REFERENCES run,
    operation_id uuid NOT NULL, execution_epoch bigint NOT NULL, kind text NOT NULL,
    name varchar(128) NOT NULL, tool_call_id varchar(256), expected_basis_hash varchar(80),
    status text NOT NULL CHECK (status IN ('SENT','SUCCEEDED','FAILED','UNKNOWN')),
    reserved_tokens int NOT NULL DEFAULT 0, total_tokens int,
    result_ciphertext bytea, error_code varchar(64), created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz, UNIQUE (run_id,operation_id), UNIQUE(run_id,attempt_id),
    CHECK (kind IN ('MODEL','TOOL') AND reserved_tokens >= 0)
);
CREATE TABLE IF NOT EXISTS evidence (
    evidence_id uuid PRIMARY KEY, run_id uuid NOT NULL, tool_attempt_id uuid NOT NULL,
    source_key varchar(256) NOT NULL, source_version varchar(256) NOT NULL,
    field_path varchar(512) NOT NULL, basis_hash varchar(80) NOT NULL,
    value_ciphertext bytea NOT NULL, observed_at timestamptz NOT NULL,
    FOREIGN KEY (run_id,tool_attempt_id) REFERENCES attempt(run_id,attempt_id),
    UNIQUE(run_id,source_key,source_version,field_path)
);
-- 为重新调查、取消和用量核对补齐所需字段及约束。已有任务保留，重新调查通过 predecessor_run_id 关联发起它的任务。
ALTER TABLE run ADD COLUMN IF NOT EXISTS predecessor_run_id uuid REFERENCES run(run_id);
ALTER TABLE run ADD COLUMN IF NOT EXISTS cleanup_after timestamptz;
ALTER TABLE run DROP CONSTRAINT IF EXISTS run_status_check;
ALTER TABLE run ADD CONSTRAINT run_status_check CHECK
    (status IN ('AUTHORIZING','QUEUED','RUNNING','WAIT_AUTH','WAIT_MANUAL','FAILED','SUCCEEDED',
                'STALE','CANCEL_PENDING','CANCELLED'));
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS input_tokens int;
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS output_tokens int;
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS provider_request_id varchar(256);
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS error_http_status int;
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS grant_generation bigint NOT NULL DEFAULT 0;
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS logical_operation_id uuid;
ALTER TABLE attempt ADD COLUMN IF NOT EXISTS budget_settled_at timestamptz;
UPDATE attempt SET budget_settled_at=COALESCE(completed_at,created_at)
    WHERE total_tokens IS NOT NULL AND budget_settled_at IS NULL;
CREATE TABLE IF NOT EXISTS control_command (
    request_id uuid PRIMARY KEY, run_id uuid NOT NULL REFERENCES run,
    kind text NOT NULL CHECK (kind IN ('CANCEL','REAUTHORIZE','REINVESTIGATE')),
    expected_version bigint NOT NULL, expected_generation bigint,
    status text NOT NULL CHECK (status IN ('PENDING','UNKNOWN','SUCCEEDED','FAILED')),
    result_run_id uuid REFERENCES run, error_code varchar(64),
    created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz
);
CREATE INDEX IF NOT EXISTS ix_control_run ON control_command(run_id,created_at);
CREATE UNIQUE INDEX IF NOT EXISTS ix_control_pending ON control_command(run_id,kind)
    WHERE status IN ('PENDING','UNKNOWN');
COMMENT ON TABLE control_command IS '本人取消、续权、重新调查的命令回执；唯一编号供网络重试查回';
COMMENT ON COLUMN attempt.provider_request_id IS '模型平台返回的请求号，用于账单核对';
COMMENT ON COLUMN run.predecessor_run_id IS '客服明确另开新调查时记录的原任务编号';

COMMENT ON TABLE run IS '客服案件核查任务，包含请求、授权、Worker 租约及最终报告';
COMMENT ON COLUMN run.version IS '业务状态版本；创建后的每次状态变化递增';
COMMENT ON COLUMN run.execution_epoch IS '执行代次；Worker 领取后必须凭本代次及有效租约写入';
COMMENT ON COLUMN run.basis_hash IS 'Java 案件依据摘要，用于防止不同时间版本的事实混用';
COMMENT ON TABLE command_receipt IS '稳定的单案授权命令编号、确认状态和错误码';
COMMENT ON TABLE attempt IS '每次真实外发的模型或 Java 工具调用、结果与预算';
COMMENT ON COLUMN attempt.operation_id IS '可重放的逻辑步骤编号；同一步骤不能重复外发';
COMMENT ON TABLE evidence IS '同一案件核查中的引用、原字段位置、观察时间和加密事实值';
COMMIT;
