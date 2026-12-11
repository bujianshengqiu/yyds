"""就绪探针使用的最小业务契约。只核对实际 SQL 会读写的字段与防串案约束。"""

from app.errors import AppError

# 按 PostgreSQL 类型归并列名，学生可以与 sql/day01/schema.sql 对照。
COLUMN_GROUPS = {
    "run": {
        "uuid": "run_id request_id predecessor_run_id",
        "varchar": "tenant_id company_id actor_id case_id "
        "agent_type request_hash profile graph_version "
        "prompt_version status worker_id basis_hash last_error_code trace_id",
        "int8": "version execution_epoch grant_generation max_active_ms "
        "active_ms used_tokens reserved_tokens",
        "int4": "max_model_calls max_tool_calls max_tokens "
        "model_call_count tool_call_count retry_count",
        "bytea": "question_ciphertext grant_ciphertext report_ciphertext",
        "jsonb": "model_config",
        "timestamptz": "grant_expires_at lease_expires_at heartbeat_at active_started_at "
        "report_observed_at created_at updated_at finished_at cleanup_after",
    },
    "command_receipt": {
        "uuid": "run_id request_id",
        "text": "status",
        "varchar": "error_code",
        "timestamptz": "completed_at",
    },
    "attempt": {
        "uuid": "attempt_id run_id operation_id logical_operation_id",
        "int8": "execution_epoch grant_generation",
        "text": "kind status",
        "varchar": "name tool_call_id expected_basis_hash error_code provider_request_id",
        "int4": "reserved_tokens total_tokens input_tokens output_tokens error_http_status",
        "bytea": "result_ciphertext",
        "timestamptz": "created_at completed_at budget_settled_at",
    },
    "evidence": {
        "uuid": "evidence_id run_id tool_attempt_id",
        "varchar": "source_key source_version field_path basis_hash",
        "bytea": "value_ciphertext",
        "timestamptz": "observed_at",
    },
    "control_command": {
        "uuid": "request_id run_id result_run_id",
        "text": "kind status",
        "int8": "expected_version expected_generation",
        "varchar": "error_code",
        "timestamptz": "created_at completed_at",
    },
}


def check_schema(connection, schema):
    """参数: 已打开的连接和本服务的 schema。返回: 验证过的表名；结构不兼容时拒绝就绪。"""
    # 1. 从 PostgreSQL 读取实际字段类型。任务队列、回执或证据表缺列时，在接单前指出具体位置。
    fields = connection.execute(
        """SELECT table_name,column_name,udt_name,character_maximum_length
           FROM information_schema.columns WHERE table_schema=%s""",
        (schema,),
    ).fetchall()
    actual = {(f["table_name"], f["column_name"]): f for f in fields}
    for table, groups in COLUMN_GROUPS.items():
        for pg_type, names in groups.items():
            for name in names.split():
                field = actual.get((table, name))
                if not field or field["udt_name"] != pg_type:
                    raise AppError(
                        "DATABASE_NOT_READY", f"请检查 {schema}.{table}.{name} 的类型", 503
                    )
    # 2. Java 的来源版本可以长达 256 个字符；只检查“是字符串”还不够，写证据时可能才报超长。
    if (actual["evidence", "source_version"]["character_maximum_length"] or 0) < 256:
        raise AppError("DATABASE_NOT_READY", "证据来源版本须支持 256 个字符", 503)

    # 3. 核对唯一约束和外键。比如证据同时关联任务号和调用号，即使知道别案调用号也不能挂错案。
    keys = connection.execute(
        """SELECT tab.relname AS tab, c.contype::text AS kind, ref.relname AS ref,
               refns.nspname AS refschema,
               ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY k(col,n)
                     JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.col
                     ORDER BY k.n) AS columns,
               ARRAY(SELECT a.attname FROM unnest(c.confkey) WITH ORDINALITY k(col,n)
                     JOIN pg_attribute a ON a.attrelid=c.confrelid AND a.attnum=k.col
                     ORDER BY k.n) AS target
           FROM pg_constraint c JOIN pg_class tab ON tab.oid=c.conrelid
           JOIN pg_namespace ns ON ns.oid=tab.relnamespace
           LEFT JOIN pg_class ref ON ref.oid=c.confrelid
           LEFT JOIN pg_namespace refns ON refns.oid=ref.relnamespace
           WHERE ns.nspname=%s AND c.contype IN ('p','u','f') AND c.convalidated""",
        (schema,),
    ).fetchall()
    key_set = {
        (k["tab"], k["kind"], ",".join(k["columns"]), k["ref"], ",".join(k["target"]))
        for k in keys
        if k["refschema"] in (None, schema)
    }
    needed = {
        ("run", "p", "run_id", None, ""),
        ("run", "u", "tenant_id,company_id,actor_id,request_id", None, ""),
        ("run", "f", "predecessor_run_id", "run", "run_id"),
        ("command_receipt", "p", "run_id", None, ""),
        ("command_receipt", "u", "request_id", None, ""),
        ("command_receipt", "f", "run_id", "run", "run_id"),
        ("attempt", "p", "attempt_id", None, ""),
        ("attempt", "u", "run_id,operation_id", None, ""),
        ("attempt", "u", "run_id,attempt_id", None, ""),
        ("attempt", "f", "run_id", "run", "run_id"),
        ("evidence", "p", "evidence_id", None, ""),
        ("evidence", "u", "run_id,source_key,source_version,field_path", None, ""),
        ("evidence", "f", "run_id,tool_attempt_id", "attempt", "run_id,attempt_id"),
        ("control_command", "p", "request_id", None, ""),
        ("control_command", "f", "run_id", "run", "run_id"),
        ("control_command", "f", "result_run_id", "run", "run_id"),
    }
    for table, kind, columns, target, target_columns in sorted(needed):
        if (table, kind, columns, target, target_columns) not in key_set:
            raise AppError("DATABASE_NOT_READY", f"{table} 缺少关键约束 {columns}", 503)
    return sorted(COLUMN_GROUPS)
