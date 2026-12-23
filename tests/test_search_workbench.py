"""同一份 W20 手册走过构建与问答两个 Worker；引用必须回到此次送审的原文。"""

from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest

from app.knowledge.build_service import BuildService, binding
from app.knowledge.parser import text_hash
from app.knowledge.settings import index_config
from app.knowledge.worker import run_once as build_one
from app.main import create_app
from app.worker import run_one
from tests.test_knowledge_answer import (
    GUIDE,
    LINE,
    AccessJava,
    SampleKnowledgeIO,
    SampleModel,
)
from tests.test_graph_case_brief import BASIS, TIME
from tests.test_knowledge_build import FakeKnowledgeIO
from tests.test_investigation_storage import employee


@pytest.mark.integration
async def test_submitted_document_reaches_report_and_original_text(store):
    """参数: 一套独立数据库表。返回: 从 Java 投递、审核预览到客服引用，全程使用同一 buildId。"""
    api = create_app()
    runtime = api.state
    runtime.store = store
    runtime.model_configured = True
    runtime.model_snapshot = {"provider": "test", "name": "test", "maxOutputTokens": 300}
    runtime.model = SampleModel()
    runtime.iam = AsyncMock()
    runtime.iam.current_identity.return_value = employee()
    runtime.business = AccessJava()
    runtime.knowledge_build_token = "synthetic-build-token-for-offline-tests"
    build = FakeKnowledgeIO()
    build.raw = GUIDE.encode()
    build.fixed.update(
        sourceHash=text_hash(GUIDE),
        sourceSize=len(build.raw),
        purpose="MATERIAL_GUIDE",
        audience="SERVICE_DESK",
        versionNo=1,
        documentCode="W20",
        indexConfig=index_config("KB_BAILIAN_V1"),
    )
    runtime.builds = BuildService(store, build)
    build_id = build.fixed["buildId"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(api), base_url="http://ai") as web:
        # 编辑员在 Java 提交版本后，Java 用服务令牌向 AI 登记。送审原件经构建 Worker 入库并回传。
        internal = "/internal/ai/knowledge-builds"
        service_headers = {"X-Service-Token": runtime.knowledge_build_token}
        cmd = binding(build.fixed)
        submitted = await web.post(internal, json=cmd, headers=service_headers)
        assert submitted.status_code == 202, submitted.text
        assert await build_one(runtime.builds, "document-worker")
        assert await build_one(runtime.builds, "document-worker")
        status = (await web.get(f"{internal}/{build_id}", headers=service_headers)).json()["data"]
        assert status["status"] == "READY" and status["reportStatus"] == "ACKED"
        reference = {k: v for k, v in cmd.items() if k != "buildId"}
        preview = (
            await web.post(
                f"{internal}/{build_id}/review-previews", json=reference, headers=service_headers
            )
        ).json()["data"]
        assert LINE in preview["normalizedText"]
        # 模拟主管发布。Java 清单的编号和摘要来自刚才构建的片段，客服随后查的就是这份资料。
        ref = {
            k: build.fixed[k]
            for k in (
                "documentId",
                "versionId",
                "buildId",
                "indexProfile",
                "sourceHash",
                "ownerCompanyId",
                "documentCode",
                "title",
                "purpose",
                "audience",
                "versionNo",
            )
        }
        ref.update({k: status[k] for k in ("chunkCount", "normalizedHash", "chunkManifestHash")})
        ref["shareControlVersion"] = None
        scope = {
            **employee(),
            "caseId": "38",
            "modelId": build.fixed["modelId"],
            "modelCode": "W20",
            "basisHash": BASIS,
            "knowledgeScopeHash": "b" * 64,
            "toolProfile": "CASE_KNOWLEDGE_V1",
            "validatedAt": TIME,
            "indexProfile": "KB_BAILIAN_V1",
            "indexConfig": build.fixed["indexConfig"],
            "manifest": [ref],
        }
        io = SampleKnowledgeIO(scope)
        runtime.knowledge_io = io

        async def check_built_vectors(profile, records):
            """参数: 授权范围中的索引配置和片段清单。返回: 只接受构建 Worker 真正写入的那批向量。"""
            await build.verify(profile, records)
            for record in records:
                saved = build.index[record["chunk_id"]]
                assert all(saved[field] == value for field, value in record.items())
            io.records = records

        io.verify = check_built_vectors

        async def sign(run_id, case, company, auth, trace, *, profile):
            """参数: 本人提交的知识调查和原案。返回: Java 模拟签发的单案件授权。"""
            assert profile == "CASE_KNOWLEDGE_V1"
            return {
                **employee(),
                "caseId": case,
                "runId": str(run_id),
                "grantId": str(uuid4()),
                "toolProfile": profile,
                "generation": 1,
                "status": "ACTIVE",
                "expiresAt": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
            }

        runtime.business.create_grant = sign
        user_headers = {"Authorization": "Bearer staff", "X-Company-Id": "4"}
        accepted = await web.post(
            "/api/ai/runs",
            headers=user_headers,
            json={
                "requestId": str(uuid4()),
                "caseId": "38",
                "taskMode": "CASE_KNOWLEDGE",
                "question": "W20 标签反光应该怎么补拍？",
            },
        )
        assert accepted.status_code == 202, accepted.text
        route = "/api/ai/runs/" + accepted.json()["data"]["runId"]
        await run_one(runtime, await store.claim("case-worker"))
        result = (await web.get(route, headers=user_headers)).json()["data"]
        assert result["status"] == "SUCCEEDED", result.get("errorCode")
        cite = result["result"]["citations"][0]
        evidence = (
            await web.get(route + "/evidence/" + cite["evidenceId"], headers=user_headers)
        ).json()["data"]
        assert cite["quote"] == LINE and LINE in evidence["value"]
        assert evidence["reference"]["buildId"] == build_id
        steps = (await web.get(route + "/steps?pageNo=1&pageSize=1", headers=user_headers)).json()[
            "data"
        ]
        assert len(steps["records"]) == 1 and steps["total"] > 1
        io.revoked = True
        hidden = (await web.get(route, headers=user_headers)).json()["data"]
        assert hidden["status"] == "STALE" and hidden["result"] is None
