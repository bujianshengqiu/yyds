-- 人工底稿与原任务共库，但使用独立版本；所有人工正文仅存入认证密文。
BEGIN;
SET LOCAL search_path TO qh_investigation;
CREATE TABLE IF NOT EXISTS review_workbook (
    workbook_id uuid PRIMARY KEY,
    tenant_id varchar(64) NOT NULL, company_id varchar(64) NOT NULL, actor_id varchar(64) NOT NULL,
    case_id varchar(64) NOT NULL,
    root_run_id uuid NOT NULL REFERENCES run(run_id),
    current_run_id uuid NOT NULL REFERENCES run(run_id),
    workbook_version bigint NOT NULL CHECK(workbook_version >= 1),
    status varchar(24) NOT NULL CHECK(status IN ('REVIEWING','WAITING_MATERIAL','HANDOFF_READY')),
    open_request_id uuid NOT NULL, open_request_hash varchar(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE(tenant_id,company_id,actor_id,open_request_id)
);
CREATE TABLE IF NOT EXISTS review_revision (
    workbook_id uuid NOT NULL REFERENCES review_workbook(workbook_id),
    workbook_version bigint NOT NULL CHECK(workbook_version >= 1),
    request_id uuid NOT NULL, request_hash varchar(64) NOT NULL,
    action varchar(16) NOT NULL CHECK(action IN ('OPEN','REVIEW','DRAFT','ATTACH','FINISH')),
    status varchar(24) NOT NULL CHECK(status IN ('REVIEWING','WAITING_MATERIAL','HANDOFF_READY')),
    current_run_id uuid NOT NULL REFERENCES run(run_id),
    state_ciphertext bytea NOT NULL, actor_id varchar(64) NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY(workbook_id,workbook_version), UNIQUE(workbook_id,request_id)
);
COMMENT ON TABLE review_workbook IS '本人案件底稿的当前指针；独立于案件版本和后台任务版本';
COMMENT ON COLUMN review_workbook.workbook_id IS '服务端生成的人工底稿编号';
COMMENT ON COLUMN review_workbook.tenant_id IS 'IAM确认的租户，不能由页面指定';
COMMENT ON COLUMN review_workbook.company_id IS 'IAM确认的公司';
COMMENT ON COLUMN review_workbook.actor_id IS '唯一可办理此底稿的原员工';
COMMENT ON COLUMN review_workbook.case_id IS '从起始材料任务固定的正式案件编号';
COMMENT ON COLUMN review_workbook.root_run_id IS '首次打开时固定的材料任务，后续关联不能更换';
COMMENT ON COLUMN review_workbook.current_run_id IS '当前正在人工核对的材料任务';
COMMENT ON COLUMN review_workbook.workbook_version IS '每次成功人工动作加一，不修改run.version';
COMMENT ON COLUMN review_workbook.status IS 'AI底稿进度，不代表Java正式审核或受理';
COMMENT ON COLUMN review_workbook.open_request_id IS '本人范围内首次打开的幂等请求号';
COMMENT ON COLUMN review_workbook.open_request_hash IS '冻结起始任务的规范请求摘要，不保存正文';
COMMENT ON COLUMN review_workbook.created_at IS '首次打开的服务端时间';
COMMENT ON COLUMN review_workbook.updated_at IS '最近成功人工动作的服务端时间';
COMMENT ON TABLE review_revision IS '只追加的完整加密快照与命令回执，旧版本不可覆盖';
COMMENT ON COLUMN review_revision.workbook_id IS '所属人工底稿';
COMMENT ON COLUMN review_revision.workbook_version IS '这次成功动作产生的独立底稿版本';
COMMENT ON COLUMN review_revision.request_id IS '本底稿内稳定的动作请求号';
COMMENT ON COLUMN review_revision.request_hash IS '动作及完整请求含expectedVersion的规范摘要';
COMMENT ON COLUMN review_revision.action IS '打开、人工判断、草稿、关联或完成';
COMMENT ON COLUMN review_revision.status IS '已提交动作的安全回执状态，无需解密即可重放';
COMMENT ON COLUMN review_revision.current_run_id IS '已提交动作关联的任务号，用于安全回执';
COMMENT ON COLUMN review_revision.state_ciphertext IS '用底稿号和版本绑定加密的人工值、理由及全部历史';
COMMENT ON COLUMN review_revision.actor_id IS '当前可信原员工';
COMMENT ON COLUMN review_revision.created_at IS '该版本提交的服务端时间';
COMMIT;
