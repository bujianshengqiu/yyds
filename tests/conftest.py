"""共享的 PostgreSQL 测试环境，每次用例只接触本次新建的 schema。"""

import base64
import os
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

from app.persistence.store import Store


@pytest.fixture
def store():
    """参数: 从环境取得专用测试库。返回: 独立临时 schema 中的存储；只清理本次创建的课件表。"""
    dsn = os.getenv("QH_DAY01_TEST_DSN")
    if not dsn:
        pytest.skip("运行数据库集成测试需要 QH_DAY01_TEST_DSN")
    assert conninfo_to_dict(dsn)["dbname"].endswith("_test")
    schema = "ai16_test_" + uuid4().hex
    with psycopg.connect(dsn, autocommit=True) as setup:
        assert setup.execute("SELECT current_database()").fetchone()[0].endswith("_test")
        # 脚本按首次引入的分支存放。先建案件任务表，再建通过 run_id 引用它的知识表。
        sql_dir = Path(__file__).resolve().parents[1] / "sql"
        for script in (
            "day01/schema.sql",
            "day01/checkpoints.sql",
            "day02/knowledge.sql",
            "day02/search.sql",
            "day04/materials.sql",
            "day05/review.sql",
        ):
            ddl = (sql_dir / script).read_text(encoding="utf-8")
            setup.execute(ddl.replace("ai16_day01", schema))
    try:
        yield Store(dsn, base64.b64encode(os.urandom(32)), schema=schema)
    finally:
        with psycopg.connect(dsn, autocommit=True) as cleanup:
            # schema 是本次测试随机生成且由测试库创建的隔离空间；所有关联表一起清理。
            assert schema.startswith("ai16_test_") and len(schema) == len("ai16_test_") + 32
            cleanup.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
