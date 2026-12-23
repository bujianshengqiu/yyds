-- 材料任务沿用 run、attempt 和 Worker；这里只保存固定输入、双授权分项和可复核标准页。
BEGIN;
SET LOCAL search_path TO qh_investigation;
CREATE TABLE IF NOT EXISTS material_run (
    run_id uuid PRIMARY KEY REFERENCES run(run_id),
    input_ciphertext bytea NOT NULL,
    binding_ciphertext bytea,
    material_basis_hash varchar(64), reference_basis_hash varchar(64),
    composite_basis_hash varchar(64), page_manifest_hash varchar(64)
);
CREATE TABLE IF NOT EXISTS authorization_part (
    run_id uuid NOT NULL REFERENCES material_run(run_id),
    command_id uuid NOT NULL,
    role varchar(16) NOT NULL CHECK(role IN ('MATERIAL','REFERENCE')),
    external_run_id uuid NOT NULL,
    expected_generation bigint NOT NULL CHECK(expected_generation>=0),
    status varchar(16) NOT NULL CHECK(status IN ('PENDING','SENT','UNKNOWN','SUCCEEDED','FAILED')),
    receipt_ciphertext bytea, error_code varchar(64),
    revoked boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(), completed_at timestamptz,
    PRIMARY KEY(run_id,command_id,role)
);
CREATE TABLE IF NOT EXISTS material_page (
    run_id uuid NOT NULL REFERENCES material_run(run_id), page_id uuid NOT NULL,
    material_id varchar(64) NOT NULL, page_no integer NOT NULL CHECK(page_no BETWEEN 1 AND 6),
    source_hash varchar(64) NOT NULL, page_hash varchar(64) NOT NULL,
    metadata_ciphertext bytea NOT NULL, png_ciphertext bytea NOT NULL,
    PRIMARY KEY(run_id,page_id), UNIQUE(run_id,material_id,page_no)
);
COMMENT ON TABLE material_run IS '原请求与双域依据；提交和父任务在同一事务固定';
COMMENT ON TABLE authorization_part IS '两份授权分别落回执；第二份失败不丢失第一份已签授权';
COMMENT ON TABLE material_page IS '只存校验后的标准PNG；当前双域查看许可通过才可交付';
COMMENT ON COLUMN material_run.run_id IS '同一任务表的材料核对任务编号，不另建队列';
COMMENT ON COLUMN material_run.input_ciphertext IS '加密的原始案件版本、材料清单与请求内容，重试不可更换';
COMMENT ON COLUMN material_run.binding_ciphertext IS '加密的原单据回执、双域依据及可信交付参照';
COMMENT ON COLUMN material_run.material_basis_hash IS 'Java材料投影摘要，只用于材料域校验';
COMMENT ON COLUMN material_run.reference_basis_hash IS 'Java案件交付事实摘要，只用于参考单据域校验';
COMMENT ON COLUMN material_run.composite_basis_hash IS '两个域摘要组合后的本地任务依据，不能代替任一Java摘要';
COMMENT ON COLUMN material_run.page_manifest_hash IS '完整标准页清单摘要，防止恢复时缺页或换图';
COMMENT ON COLUMN authorization_part.run_id IS '所属父材料任务';
COMMENT ON COLUMN authorization_part.command_id IS '本次固定授权申请编号，回执未知时查询原编号';
COMMENT ON COLUMN authorization_part.role IS 'MATERIAL读取材料原件，REFERENCE读取原单据，各自独立授权';
COMMENT ON COLUMN authorization_part.external_run_id IS '这份授权在Java中使用的任务号，参考授权为固定派生子号';
COMMENT ON COLUMN authorization_part.expected_generation IS '申请前确认的Java授权代次，成功回执必须为其下一代';
COMMENT ON COLUMN authorization_part.status IS 'PENDING待发，SENT已发，UNKNOWN回执未明，SUCCEEDED已确认，FAILED明确失败';
COMMENT ON COLUMN authorization_part.receipt_ciphertext IS '加密授权回执；一份取得即保存，不等待另一份';
COMMENT ON COLUMN authorization_part.error_code IS '本分项可公开的错误码，不存凭据或原件URL';
COMMENT ON COLUMN authorization_part.revoked IS '已确认撤销此份授权，全部分项确认后才能完成取消';
COMMENT ON COLUMN authorization_part.created_at IS '本分项申请本地登记时间';
COMMENT ON COLUMN authorization_part.completed_at IS '本分项最后确认结果时间';
COMMENT ON COLUMN material_page.run_id IS '原材料核对任务编号';
COMMENT ON COLUMN material_page.page_id IS '由原件和标准页身份稳定生成的页图编号';
COMMENT ON COLUMN material_page.material_id IS 'Java本案原材料编号';
COMMENT ON COLUMN material_page.page_no IS '原件内从1开始的页码，不等同于所有材料合并后的顺序';
COMMENT ON COLUMN material_page.source_hash IS '原始上传文件字节的SHA256摘要';
COMMENT ON COLUMN material_page.page_hash IS '本次实际送给视觉模型的标准PNG字节摘要';
COMMENT ON COLUMN material_page.metadata_ciphertext IS '加密的页码、尺寸及来源描述';
COMMENT ON COLUMN material_page.png_ciphertext IS '加密的实际标准页图，打开引用时返回同一张图';
COMMIT;
