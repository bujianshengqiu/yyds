-- 后台调查：在同一案件调查主线上保存任务、进度与外部调用回执。
-- 在现有AI数据库执行；只创建独立schema，不改写前三天MySQL业务数据。
BEGIN;
CREATE SCHEMA IF NOT EXISTS ai16_investigation;
CREATE TABLE IF NOT EXISTS ai16_investigation.job (
    run_id uuid PRIMARY KEY,
    tenant_id varchar(64) NOT NULL,
    company_id varchar(64) NOT NULL,
    actor_id varchar(64) NOT NULL,
    case_id varchar(64) NOT NULL,
    request_id uuid NOT NULL,
    request_hash varchar(64) NOT NULL,
    input_ciphertext bytea NOT NULL,
    runtime_ciphertext bytea,
    checkpoint_ciphertext bytea,
    result_ciphertext bytea,
    runtime_hash varchar(64) NOT NULL,
    predecessor_run_id uuid REFERENCES ai16_investigation.job(run_id),
    status varchar(24) NOT NULL CHECK (status IN
      ('AUTHORIZING','QUEUED','RUNNING','WAITING_AUTH','CANCELLED','SUCCEEDED','FAILED','UNKNOWN','STALE')),
    phase varchar(40) NOT NULL DEFAULT 'authorize',
    version bigint NOT NULL DEFAULT 1,
    execution_epoch bigint NOT NULL DEFAULT 0,
    lease_owner varchar(100),
    lease_until timestamptz,
    heartbeat_at timestamptz,
    active_ms bigint NOT NULL DEFAULT 0,
    max_active_ms bigint NOT NULL,
    recovery_count integer NOT NULL DEFAULT 0,
    grant_expires_at timestamptz,
    renewal_id uuid,
    renewal_version bigint,
    cancellation_pending boolean NOT NULL DEFAULT false,
    authorization_commands jsonb NOT NULL DEFAULT '[]',
    cancel_checked_at timestamptz,
    error_code varchar(64),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    UNIQUE (tenant_id,company_id,actor_id,request_id),
    CHECK ((status='SUCCEEDED') = (result_ciphertext IS NOT NULL)),
    CHECK (version>0 AND execution_epoch>=0 AND active_ms>=0),
    CHECK ((status='RUNNING') = (lease_owner IS NOT NULL AND lease_until IS NOT NULL))
);
CREATE INDEX IF NOT EXISTS investigation_queue ON ai16_investigation.job(status,created_at);
CREATE INDEX IF NOT EXISTS investigation_owner ON ai16_investigation.job(tenant_id,company_id,actor_id,created_at DESC);
CREATE TABLE IF NOT EXISTS ai16_investigation.external_call (
    run_id uuid NOT NULL REFERENCES ai16_investigation.job(run_id),
    call_key varchar(200) NOT NULL,
    kind varchar(20) NOT NULL CHECK(kind IN ('CHAT','VISION','EMBEDDING')),
    request_hash varchar(64) NOT NULL,
    status varchar(20) NOT NULL CHECK(status IN ('DISPATCHED','CONFIRMED','UNKNOWN')),
    response_ciphertext bytea,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz,
    PRIMARY KEY(run_id,call_key),
    CHECK ((status='CONFIRMED') = (response_ciphertext IS NOT NULL))
);
COMMENT ON TABLE ai16_investigation.job IS '案件调查后台任务；不等于Java售后案件，不推进退款或维修';
COMMENT ON COLUMN ai16_investigation.job.run_id IS '一次调查的唯一运行编号';
COMMENT ON COLUMN ai16_investigation.job.tenant_id IS 'IAM核实的租户编号';
COMMENT ON COLUMN ai16_investigation.job.company_id IS 'IAM核实的当前公司编号';
COMMENT ON COLUMN ai16_investigation.job.actor_id IS '发起员工编号；控制操作限本人';
COMMENT ON COLUMN ai16_investigation.job.case_id IS 'Java售后案件编号';
COMMENT ON COLUMN ai16_investigation.job.request_id IS '页面一次提交的幂等编号，回执丢失时保留';
COMMENT ON COLUMN ai16_investigation.job.request_hash IS '案件、问题和选项摘要；同编号不同内容拒绝';
COMMENT ON COLUMN ai16_investigation.job.input_ciphertext IS '加密的问题及选项，不存登录Token';
COMMENT ON COLUMN ai16_investigation.job.runtime_ciphertext IS '加密的Java授权与可信身份，不含登录Token或APIKey';
COMMENT ON COLUMN ai16_investigation.job.checkpoint_ciphertext IS '加密的图节点边界进度、事实和已确认模型消息';
COMMENT ON COLUMN ai16_investigation.job.result_ciphertext IS '成功报告密文；读取前重新核实当前查看权';
COMMENT ON COLUMN ai16_investigation.job.runtime_hash IS '冻结流程、提示词和非秘密模型配置摘要';
COMMENT ON COLUMN ai16_investigation.job.predecessor_run_id IS '主动重新调查的前一任务，不覆盖原任务';
COMMENT ON COLUMN ai16_investigation.job.status IS '任务状态；UNKNOWN表示外部调用结果不明，禁止自动补发';
COMMENT ON COLUMN ai16_investigation.job.phase IS '下一步执行的节点或业务阶段';
COMMENT ON COLUMN ai16_investigation.job.version IS '页面控制的乐观锁版本，不表示Worker身份';
COMMENT ON COLUMN ai16_investigation.job.execution_epoch IS '执行代次；领取和收回执行权时递增，防止失权进程写回';
COMMENT ON COLUMN ai16_investigation.job.lease_owner IS '本次领取任务的Worker实例';
COMMENT ON COLUMN ai16_investigation.job.lease_until IS '数据库判定的执行权截止时间，与Java授权有效期不同';
COMMENT ON COLUMN ai16_investigation.job.heartbeat_at IS '最近一次续租时间，同时累计有效执行时长';
COMMENT ON COLUMN ai16_investigation.job.active_ms IS '累计执行毫秒数；重启不重置预算';
COMMENT ON COLUMN ai16_investigation.job.max_active_ms IS '本任务冻结的最大执行时长';
COMMENT ON COLUMN ai16_investigation.job.recovery_count IS '租约过期后的恢复次数，防止无限恢复';
COMMENT ON COLUMN ai16_investigation.job.grant_expires_at IS '本轮所需Java授权中最早的到期时间';
COMMENT ON COLUMN ai16_investigation.job.renewal_id IS '本人最近一次续权命令编号；回执不明时复用';
COMMENT ON COLUMN ai16_investigation.job.renewal_version IS '续权申请针对的页面版本，防止不同操作混用命令号';
COMMENT ON COLUMN ai16_investigation.job.cancellation_pending IS '本地已取消但Java撤权尚待核对，由Worker补做';
COMMENT ON COLUMN ai16_investigation.job.authorization_commands IS '外发前登记的授权命令号与冻结参数；用于回执重查与取消收尾，不含Token';
COMMENT ON COLUMN ai16_investigation.job.cancel_checked_at IS '最近取消收尾检查时间，避免待确认命令空转';
COMMENT ON COLUMN ai16_investigation.job.error_code IS '可公开的停止原因，不保存外部异常全文';
COMMENT ON COLUMN ai16_investigation.job.created_at IS '首次受理时间';
COMMENT ON COLUMN ai16_investigation.job.updated_at IS '最近任务状态或进度更新时间';
COMMENT ON COLUMN ai16_investigation.job.finished_at IS '终态时间；等待本人续权不算业务完成';
COMMENT ON TABLE ai16_investigation.external_call IS '付费外部调用账本；发送前登记，确定响应加密保存后才可回放';
COMMENT ON COLUMN ai16_investigation.external_call.run_id IS '所属调查编号';
COMMENT ON COLUMN ai16_investigation.external_call.call_key IS '稳定调用位置：聊天轮次、材料页或向量查询摘要';
COMMENT ON COLUMN ai16_investigation.external_call.kind IS '聊天、视觉或查询Embedding';
COMMENT ON COLUMN ai16_investigation.external_call.request_hash IS '输入摘要；同位置不同输入不可复用旧响应';
COMMENT ON COLUMN ai16_investigation.external_call.status IS 'DISPATCHED可能已经外发；CONFIRMED响应已存；UNKNOWN结果不明';
COMMENT ON COLUMN ai16_investigation.external_call.response_ciphertext IS '已确认响应的加密副本，不包含模型凭据';
COMMENT ON COLUMN ai16_investigation.external_call.created_at IS '登记外发意图时间';
COMMENT ON COLUMN ai16_investigation.external_call.completed_at IS '明确响应保存时间';
-- 同一续权可能已成功排队、随后再次到期；明确记住前一命令已经完成，不能重放成新续权。
ALTER TABLE ai16_investigation.job ADD COLUMN IF NOT EXISTS renewal_completed boolean NOT NULL DEFAULT false;
COMMENT ON COLUMN ai16_investigation.job.renewal_completed IS '当前续权命令是否已成功入队；完成命令只回放回执，不再次签发';
COMMIT;
