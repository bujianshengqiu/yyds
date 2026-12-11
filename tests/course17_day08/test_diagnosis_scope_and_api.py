"""诊断用途、客服受众、目录摘要和HTTP注册测试；不连接真实数据库或大模型。"""

import httpx
import pytest

from app.errors import AppError
from app.knowledge.clients import check_manifest
from app.knowledge.settings import digest
from tests.test_day02_knowledge_clients import manifest


def diagnosis_scope():
    """参数: 无。返回: 复用知识合法字段并按Java诊断契约生成的范围与运行。"""
    scope, run = manifest()
    run["tool_profile"] = scope["toolProfile"] = "CORE_DIAGNOSIS_V1"
    scope["manifest"][0]["purpose"] = "DIAGNOSIS_GUIDE"
    scope["knowledgeScopeHash"] = digest(
        {
            key: scope[key]
            for key in (
                "tenantId",
                "companyId",
                "caseId",
                "modelId",
                "modelCode",
                "toolProfile",
                "indexProfile",
                "indexConfig",
                "manifest",
            )
        }
    )
    return scope, run


def test_java_diagnosis_digest_accepts_time_change_but_not_document_change():
    """读取时间不属于目录身份；标题、版本或型号等真实内容变化则必须使原摘要失效。"""
    scope, run = diagnosis_scope()
    check_manifest(scope, run)
    scope["validatedAt"] = "2030-01-01T01:00:00Z"
    check_manifest(scope, run)
    scope["manifest"][0]["title"] = "换成另一份资料"
    with pytest.raises(AppError) as caught:
        check_manifest(scope, run)
    assert caught.value.code == "KNOWLEDGE_MANIFEST_INVALID"


@pytest.mark.parametrize(
    "field,value",
    [("purpose", "MATERIAL_GUIDE"), ("purpose", "SERVICE_EXPLANATION"), ("audience", "TECHNICIAN")],
)
def test_diagnosis_does_not_inherit_other_purpose_or_technician_access(field, value):
    """即使重新给出合法摘要，普通说明或技师内部资料也不能进入客服诊断范围。"""
    scope, run = diagnosis_scope()
    scope["manifest"][0][field] = value
    scope["knowledgeScopeHash"] = digest(
        {
            key: scope[key]
            for key in (
                "tenantId",
                "companyId",
                "caseId",
                "modelId",
                "modelCode",
                "toolProfile",
                "indexProfile",
                "indexConfig",
                "manifest",
            )
        }
    )
    with pytest.raises(AppError) as caught:
        check_manifest(scope, run)
    assert caught.value.code == "KNOWLEDGE_MANIFEST_INVALID"


def test_normal_knowledge_profile_does_not_gain_diagnosis_documents():
    """加入诊断能力不会扩大第五天原资料权限，即使普通profile收到诊断资料也必须拒绝。"""
    scope, run = manifest()
    scope["manifest"][0]["purpose"] = "DIAGNOSIS_GUIDE"
    with pytest.raises(AppError) as caught:
        check_manifest(scope, run)
    assert caught.value.code == "KNOWLEDGE_MANIFEST_INVALID"


@pytest.mark.parametrize(
    "field,value,code",
    [
        ("caseId", "999", "KNOWLEDGE_SCOPE_MISMATCH"),
        ("toolProfile", "CASE_KNOWLEDGE_V1", "KNOWLEDGE_SCOPE_MISMATCH"),
        ("basisHash", "f" * 64, "BASIS_CHANGED"),
    ],
)
def test_diagnosis_manifest_bound_to_exact_case_profile_and_basis(field, value, code):
    """文档本身合法仍须属于本次案件与固定授权，不能混入别案的检索范围。"""
    scope, run = diagnosis_scope()
    scope[field] = value
    with pytest.raises(AppError) as caught:
        check_manifest(scope, run)
    assert caught.value.code == code


async def test_diagnosis_route_registered_with_strict_input_and_trace():
    """真实ASGI路由须存在；错误字段在访问Service前被拒绝，且沿用统一追踪号响应。"""
    from app.investigation_main import app

    assert "post" in app.openapi()["paths"]["/api/ai/diagnosis-assists"]
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.post(
            "/api/ai/diagnosis-assists", json={"caseId": "66", "modelId": "2"}
        )
    assert response.status_code == 422
    assert response.json()["code"] == "REQUEST_INVALID"
    assert response.headers["X-Trace-Id"] == response.json()["traceId"]
