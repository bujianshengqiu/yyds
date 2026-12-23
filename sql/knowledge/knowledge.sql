-- 在案件核查使用的 PostgreSQL 数据库执行。正文和向量均加密，Milvus 只负责召回。
BEGIN;
CREATE SCHEMA IF NOT EXISTS qh_investigation;
SET LOCAL search_path TO qh_investigation;

CREATE TABLE IF NOT EXISTS knowledge_build (
    build_id uuid PRIMARY KEY,
    tenant_id text NOT NULL,
    version_id text NOT NULL,
    task_hash text NOT NULL,
    source jsonb NOT NULL,
    status text NOT NULL CHECK (status IN ('QUEUED','PARSING','EMBEDDING','INDEXING','READY','FAILED','CANCELLED')),
    normalized_ciphertext bytea, normalized_hash text, chunk_count integer, manifest_hash text,
    lease_owner text, lease_epoch bigint NOT NULL DEFAULT 0, lease_until timestamptz,
    claim_count integer NOT NULL DEFAULT 0, embedding_attempts integer NOT NULL DEFAULT 0,
    reserved_tokens integer NOT NULL DEFAULT 0, settled_tokens integer NOT NULL DEFAULT 0,
    deadline_at timestamptz NOT NULL DEFAULT (now()+interval '30 minutes'),
    repair_pending boolean NOT NULL DEFAULT false, retry_generation integer NOT NULL DEFAULT 0,
    repair_claims integer NOT NULL DEFAULT 0, repair_deadline timestamptz,
    error_code text,
    report_status text NOT NULL DEFAULT 'PENDING' CHECK(report_status IN ('PENDING','ACKED','REJECTED')),
    next_at timestamptz NOT NULL DEFAULT now(), created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(tenant_id,version_id)
);
CREATE INDEX IF NOT EXISTS knowledge_build_queue ON knowledge_build(status,next_at,lease_until);
CREATE TABLE IF NOT EXISTS knowledge_chunk (
    build_id uuid NOT NULL REFERENCES knowledge_build, chunk_id text NOT NULL,
    chunk_no integer NOT NULL CHECK(chunk_no>0), heading_path text NOT NULL, locator jsonb NOT NULL,
    text_hash text NOT NULL, embedding_input_hash text NOT NULL, token_count integer NOT NULL,
    text_ciphertext bytea NOT NULL, vector_ciphertext bytea, vector_hash text,
    PRIMARY KEY(build_id,chunk_id), UNIQUE(build_id,chunk_no),
    CHECK ((vector_ciphertext IS NULL) = (vector_hash IS NULL))
);
CREATE TABLE IF NOT EXISTS knowledge_embedding_attempt (
    attempt_id uuid PRIMARY KEY, build_id uuid NOT NULL REFERENCES knowledge_build,
    chunk_ids text[] NOT NULL, generation integer NOT NULL DEFAULT 0, reserved integer NOT NULL, usage integer, provider_id text,
    status text NOT NULL CHECK(status IN ('SENT','UNKNOWN','FAILED','SUCCEEDED')),
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE IF NOT EXISTS knowledge_build_control (
    operation_id uuid PRIMARY KEY, build_id uuid NOT NULL REFERENCES knowledge_build,
    request_hash text NOT NULL, receipt jsonb NOT NULL
);
COMMENT ON TABLE knowledge_build IS 'Java 固定文档版本对应的构建与回传进度';
COMMENT ON COLUMN knowledge_build.source IS '经 Java 确认的静态来源与配置，排除下载地址和限时凭据';
COMMENT ON COLUMN knowledge_build.lease_epoch IS '每次领取递增，阻止已过期的执行者覆盖结果';
COMMENT ON COLUMN knowledge_build.manifest_hash IS '绑定编号、位置、正文摘要和向量摘要的片段清单指纹';
COMMENT ON TABLE knowledge_chunk IS '由 Milvus 命中的 chunk_id 回查的加密原文与准确位置';
COMMENT ON TABLE knowledge_embedding_attempt IS '外发前登记要处理的片段和预算，用于确认费用及中断恢复';
COMMENT ON TABLE knowledge_build_control IS '对 RETRY 和 REPAIR_INDEX 的幂等回执';
COMMENT ON COLUMN knowledge_build.build_id IS '该送审版本在 Java、PostgreSQL 与 Milvus 共用的构建号';
COMMENT ON COLUMN knowledge_build.tenant_id IS 'Java 核准的租户范围';
COMMENT ON COLUMN knowledge_build.version_id IS 'Java 知识目录中的固定版本号，同租户同版本只能构建一次';
COMMENT ON COLUMN knowledge_build.task_hash IS '原件、归属和向量参数的固定任务摘要';
COMMENT ON COLUMN knowledge_build.status IS '切分、向量化、索引核对与 READY 等构建状态';
COMMENT ON COLUMN knowledge_build.normalized_ciphertext IS '标准化全文密文，用于审核与引用校验';
COMMENT ON COLUMN knowledge_build.normalized_hash IS '标准化全文 UTF-8 摘要';
COMMENT ON COLUMN knowledge_build.chunk_count IS '切分完成后保存的完整片段数量';
COMMENT ON COLUMN knowledge_build.lease_owner IS '本次领取任务的后台进程编号';
COMMENT ON COLUMN knowledge_build.lease_until IS '租约到期时间，到期后可由其他进程接手';
COMMENT ON COLUMN knowledge_build.claim_count IS '普通构建累计被领取的次数';
COMMENT ON COLUMN knowledge_build.embedding_attempts IS '累计发出的向量模型请求数，含回执不明的尝试';
COMMENT ON COLUMN knowledge_build.reserved_tokens IS '已外发但用量尚未确认的 token 预留';
COMMENT ON COLUMN knowledge_build.settled_tokens IS '已根据提供方回报确认的 token 用量';
COMMENT ON COLUMN knowledge_build.deadline_at IS '首次登记时固定的构建完成期限';
COMMENT ON COLUMN knowledge_build.repair_pending IS '本次处理是否只重建已保存向量的索引';
COMMENT ON COLUMN knowledge_build.retry_generation IS '审批操作触发的重试轮次，分组控制同一批的自动重发';
COMMENT ON COLUMN knowledge_build.repair_claims IS '本轮索引修复已被领取次数';
COMMENT ON COLUMN knowledge_build.repair_deadline IS '本轮索引修复的完成期限';
COMMENT ON COLUMN knowledge_build.error_code IS '最近一次停止处理的业务原因，未直接保存外部响应正文';
COMMENT ON COLUMN knowledge_build.report_status IS 'Java 回传状态，PENDING 等待、ACKED 已收到、REJECTED 已明确拒绝';
COMMENT ON COLUMN knowledge_build.next_at IS '下次允许领取或回传的最早时间';
COMMENT ON COLUMN knowledge_build.created_at IS '首次登记时间';
COMMENT ON COLUMN knowledge_chunk.build_id IS '对应固定资料构建号';
COMMENT ON COLUMN knowledge_chunk.chunk_id IS '绑定构建、序号、原文位置和原文字段摘要的片段号';
COMMENT ON COLUMN knowledge_chunk.chunk_no IS '从 1 开始的阅读顺序';
COMMENT ON COLUMN knowledge_chunk.heading_path IS '标准化原文的标题层级';
COMMENT ON COLUMN knowledge_chunk.locator IS '行号以及左闭右开的 Unicode 字符区间';
COMMENT ON COLUMN knowledge_chunk.text_hash IS '片段原文的 UTF-8 摘要';
COMMENT ON COLUMN knowledge_chunk.embedding_input_hash IS '标题、型号、小节及原文拼成的向量输入摘要';
COMMENT ON COLUMN knowledge_chunk.token_count IS '该条向量模型输入的预估 token 数';
COMMENT ON COLUMN knowledge_chunk.text_ciphertext IS '绑定构建号与片段号的加密正文';
COMMENT ON COLUMN knowledge_chunk.vector_ciphertext IS '首次确认的加密向量，可用于修索引';
COMMENT ON COLUMN knowledge_chunk.vector_hash IS '向量按 float32 小端编码后的 SHA256';
COMMENT ON COLUMN knowledge_embedding_attempt.attempt_id IS '每次请求向量模型之前分配的唯一编号';
COMMENT ON COLUMN knowledge_embedding_attempt.build_id IS '所属构建任务';
COMMENT ON COLUMN knowledge_embedding_attempt.chunk_ids IS '同批输入的片段编号，顺序与模型结果一一对应';
COMMENT ON COLUMN knowledge_embedding_attempt.generation IS '外发时的人工重试轮次';
COMMENT ON COLUMN knowledge_embedding_attempt.reserved IS '本次发出请求前预留的 token 数';
COMMENT ON COLUMN knowledge_embedding_attempt.usage IS '提供方确认的用量，未知时为空';
COMMENT ON COLUMN knowledge_embedding_attempt.provider_id IS '外部模型给出的响应或请求编号';
COMMENT ON COLUMN knowledge_embedding_attempt.status IS '本次向量调用的发送、成功、失败或未明状态';
COMMENT ON COLUMN knowledge_embedding_attempt.created_at IS '登记外发的时间';
COMMENT ON COLUMN knowledge_build_control.operation_id IS '由 Java 保存并在重试时沿用的操作号';
COMMENT ON COLUMN knowledge_build_control.build_id IS '操作针对的唯一构建';
COMMENT ON COLUMN knowledge_build_control.request_hash IS '用于核对相同操作号是否对应相同动作与版本';
COMMENT ON COLUMN knowledge_build_control.receipt IS '固定操作结果，重复提交时返回相同回执';
COMMIT;
