"""专用PostgreSQL真实事务验收；材料识读结果显式采用受控夹具，不访问Java或模型。"""

import asyncio
from uuid import UUID, uuid4

import psycopg
import pytest
from cryptography.exceptions import InvalidTag
from psycopg import sql

from app.errors import AppError
from app.review import store as reviews
from app.schemas.material import MaterialRunRequest
from tests.test_review_rules import material_report, review_body
from tests.test_investigation_storage import employee


@pytest.fixture
def review_store(store):
    """参数: 共享fixture已安装全部DDL的独立测试schema。返回: 同一个真实Store。"""
    return store


async def material_task(store, report=None, *, identity=None, case_id="38"):
    """参数: 隔离库、受控材料报告及身份案件。返回: 直接固定测试结果的成功材料任务。"""
    report = report or material_report()
    identity = identity or employee()
    body = MaterialRunRequest(
        requestId=uuid4(), caseId=case_id, expectedCaseVersion=1, materialIds=["31"]
    )
    run, _ = await store.create(
        identity,
        body,
        {"provider": "test", "name": "offline"},
        "review-test",
        material_input=body.model_dump(mode="json"),
    )
    # 这里明确构造“已完成材料任务”边界；本用例验收人工事务，不假称调用过视觉模型。
    with store.connect() as db:
        db.execute(
            """UPDATE run SET status='SUCCEEDED',basis_hash=%s,report_ciphertext=%s
                      WHERE run_id=%s""",
            ("b" * 64, store.encrypt(report, f"{run['run_id']}:report"), run["run_id"]),
        )
    return {**await store.owned(run["run_id"], identity), "result": report}


async def opened(store, report=None):
    """参数: 隔离库及可选受控报告。返回: 成功材料任务、开单回执和当前内部底稿。"""
    run = await material_task(store, report)
    receipt = await reviews.open_workbook(store, employee(), run, uuid4())
    workbook = await reviews.get_workbook(store, employee(), receipt["workbookId"])
    return run, receipt, workbook


async def test_concurrent_open_reuses_one_head_and_keeps_current_version(review_store):
    """参数: 专用PG。返回: 并发重试只建一单；同号另起任务冲突，已推进后回执仍可找回。"""
    store = review_store
    run = await material_task(store)
    request = uuid4()
    first, second = await asyncio.gather(
        *[reviews.open_workbook(store, employee(), run, request) for _ in range(2)]
    )
    assert first["workbookId"] == second["workbookId"] and first["replayed"] != second["replayed"]
    state = await reviews.get_workbook(store, employee(), first["workbookId"])
    body = review_body(state, run["result"]["candidates"][0])
    await reviews.apply_change(
        store, employee(), state["workbookId"], "review", body, run["result"]
    )
    repeated = await reviews.find_open_receipt(store, employee(), run["run_id"], request)
    assert repeated["workbookVersion"] == 2 and repeated["replayed"]
    with pytest.raises(AppError) as stopped:
        await reviews.find_open_receipt(store, employee(), uuid4(), request)
    assert stopped.value.code == "IDEMPOTENCY_CONFLICT"
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM review_workbook").fetchone()["n"] == 1


async def test_same_command_replays_without_overwrite_or_decryption(review_store, monkeypatch):
    """参数: 专用PG及替换器。返回: 原回执无需正文解密，旧密文逐字保留，task版本不受影响。"""
    store = review_store
    run, _, state = await opened(store)
    with store.connect() as db:
        original = bytes(
            db.execute("SELECT state_ciphertext FROM review_revision").fetchone()[
                "state_ciphertext"
            ]
        )
    body = review_body(state, run["result"]["candidates"][0])
    body["reason"] = "PRIVATE-REVIEW-REASON-SENTINEL"
    first, second = await asyncio.gather(
        *[
            reviews.apply_change(
                store, employee(), state["workbookId"], "review", body, run["result"]
            )
            for _ in range(2)
        ]
    )
    assert first["workbookVersion"] == second["workbookVersion"] == 2
    assert first["replayed"] != second["replayed"]
    with store.connect() as db:
        rows = db.execute("SELECT * FROM review_revision ORDER BY workbook_version").fetchall()
    assert len(rows) == 2 and bytes(rows[0]["state_ciphertext"]) == original
    assert body["reason"].encode() not in bytes(rows[1]["state_ciphertext"])
    with pytest.raises(InvalidTag):
        store.decrypt(rows[1]["state_ciphertext"], f"{state['workbookId']}:review:1")
    assert (await store.owned(run["run_id"], employee()))["version"] == run["version"]
    assert store.report(await store.owned(run["run_id"], employee())) == run["result"]

    def no_decrypt(*args):
        """参数: 任意解密输入。返回: 无；安全回执不应该触碰人工正文。"""
        raise AssertionError("回执不得解密正文")

    monkeypatch.setattr(store, "decrypt", no_decrypt)
    replayed = await reviews.find_receipt(store, employee(), state["workbookId"], "review", body)
    assert replayed["replayed"] and "reason" not in str(replayed)
    with pytest.raises(AppError) as conflict:
        await reviews.find_receipt(
            store, employee(), state["workbookId"], "review", {**body, "reason": "另一条理由"}
        )
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"


async def test_two_commands_on_one_version_have_one_winner(review_store):
    """参数: 专用PG。返回: 真实FOR UPDATE串行化，两条不同命令不能覆盖同一人工版本。"""
    store = review_store
    run, _, state = await opened(store)
    results = await asyncio.gather(
        *[
            reviews.apply_change(
                store,
                employee(),
                state["workbookId"],
                "review",
                review_body(state, candidate),
                run["result"],
            )
            for candidate in run["result"]["candidates"]
        ],
        return_exceptions=True,
    )
    assert len([item for item in results if isinstance(item, dict)]) == 1
    errors = [item for item in results if isinstance(item, AppError)]
    assert len(errors) == 1 and errors[0].code == "WORKBOOK_VERSION_CHANGED"
    saved = await reviews.get_workbook(store, employee(), state["workbookId"])
    assert saved["workbookVersion"] == 2 and len(saved["reviews"]) == 1


async def test_failed_head_update_rolls_back_the_appended_revision(review_store):
    """参数: 专用PG。返回: 在第二个写入处注入数据库故障，第一步新增版本也必须回滚。"""
    store = review_store
    run, _, state = await opened(store)
    with store.connect() as db:
        name = sql.Identifier(store.schema, "fail_review_head")
        db.execute(
            sql.SQL("""CREATE FUNCTION {}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'controlled review transaction failure'; END $$""").format(name)
        )
        db.execute(
            sql.SQL("""CREATE TRIGGER fail_review_head BEFORE UPDATE ON review_workbook
        FOR EACH ROW EXECUTE FUNCTION {}()""").format(name)
        )
    body = review_body(state, run["result"]["candidates"][0])
    with pytest.raises(psycopg.errors.RaiseException):
        await reviews.apply_change(
            store, employee(), state["workbookId"], "review", body, run["result"]
        )
    assert (await reviews.get_workbook(store, employee(), state["workbookId"]))[
        "workbookVersion"
    ] == 1
    assert (
        await reviews.find_receipt(store, employee(), state["workbookId"], "review", body) is None
    )
    with store.connect() as db:
        assert db.execute("SELECT count(*) AS n FROM review_revision").fetchone()["n"] == 1


async def test_attach_prevents_an_inflight_old_report_from_writing_new_round(review_store):
    """参数: 专用PG。返回: 关联已推进时旧命令先被版本拒绝，伪填新版本仍不能把旧报告写入新轮。"""
    store = review_store
    old, _, workbook = await opened(store, material_report(None, unclear=True))
    new = await material_task(store, material_report(source_hash="b" * 64))
    wid = workbook["workbookId"]
    await reviews.apply_change(
        store,
        employee(),
        wid,
        "draft",
        {
            "requestId": str(uuid4()),
            "expectedVersion": 1,
            "reason": "旧图遮挡",
            "instruction": "需要完整新图",
        },
        old["result"],
    )
    before = await reviews.get_workbook(store, employee(), wid)
    old_command = review_body(before, old["result"]["candidates"][0])
    await reviews.apply_change(
        store,
        employee(),
        wid,
        "attach",
        {
            "requestId": str(uuid4()),
            "expectedVersion": 2,
            "draftId": before["drafts"][0]["draftId"],
            "newRunId": str(new["run_id"]),
            "selectionReason": "本轮改为新清晰图",
        },
        None,
        new,
    )
    for version, code in ((2, "WORKBOOK_VERSION_CHANGED"), (3, "REPORT_CHANGED")):
        with pytest.raises(AppError) as stopped:
            await reviews.apply_change(
                store,
                employee(),
                wid,
                "review",
                {
                    **old_command,
                    "expectedVersion": version,
                },
                old["result"],
            )
        assert stopped.value.code == code
    after = await reviews.get_workbook(store, employee(), wid)
    assert after["workbookVersion"] == 3 and after["currentRunId"] == str(new["run_id"])
    assert after["reviews"] == []


@pytest.mark.parametrize("field", ["tenantId", "companyId", "actorId"])
async def test_owner_scope_hides_head_receipt_and_body(review_store, field):
    """参数: 专用PG及被更换的身份维度。返回: 他人无法探查、重放或修改底稿。"""
    store = review_store
    run, receipt, state = await opened(store)
    foreign = {**employee(), field: "999"}
    body = review_body(state, run["result"]["candidates"][0])
    assert (
        await reviews.find_open_receipt(store, foreign, run["run_id"], UUID(receipt["requestId"]))
        is None
    )
    for operation in (
        reviews.get_workbook(store, foreign, state["workbookId"]),
        reviews.find_receipt(store, foreign, state["workbookId"], "review", body),
        reviews.apply_change(store, foreign, state["workbookId"], "review", body, run["result"]),
    ):
        with pytest.raises(AppError) as denied:
            await operation
        assert denied.value.code == "WORKBOOK_NOT_FOUND" and denied.value.status == 404
