"""只用HTTPX内存传输核验真实Java材料协议及短时原件下载边界。"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest

from app.errors import AppError
from app.materials.client import MaterialClient, external_id


def example():
    """参数: 无。返回: 同一任务、固定原件和双授权的最小真实协议样本。"""
    run = {
        "run_id": uuid4(),
        "case_id": "38",
        "tenant_id": "1",
        "company_id": "4",
        "actor_id": "7",
        "trace_id": "wire",
    }
    source = {
        "materialId": "2",
        "materialType": "NAMEPLATE",
        "sourceKind": "CUSTOMER",
        "objectVersionId": "fixed-v1",
        "sourceHash": hashlib.sha256(b"PNG").hexdigest(),
        "sourceSize": 3,
        "mediaType": "image/png",
        "reviewStatus": "UNREVIEWED",
        "replacesMaterialId": None,
    }
    identity = {"caseId": "38", "tenantId": "1", "companyId": "4", "actorId": "7"}
    material = {
        **identity,
        "runId": str(run["run_id"]),
        "grantId": str(uuid4()),
        "generation": 1,
        "status": "ACTIVE",
        "expiresAt": (datetime.now(UTC) + timedelta(minutes=4)).isoformat(),
        "toolProfile": "MATERIAL_EXTRACT_V1",
        "projectionVersion": "MATERIAL_INPUT_V1",
        "basisHash": "a" * 64,
        "materialScope": {"caseVersion": 1, "materials": [source]},
    }
    reference = {
        **identity,
        "runId": external_id(run["run_id"], "REFERENCE"),
        "grantId": str(uuid4()),
        "generation": 1,
        "status": "ACTIVE",
        "expiresAt": material["expiresAt"],
        "toolProfile": "CASE_BRIEF_V1",
    }
    binding = {
        "materialGrant": material,
        "referenceGrant": reference,
        "materialBasisHash": "a" * 64,
        "referenceBasisHash": "b" * 64,
        "materialScope": material["materialScope"],
        "referenceReceipt": {"facts": [{"sourceKey": "DEVICE:1", "fieldPath": "device.serialNo"}]},
    }
    return run, source, binding


async def test_each_grant_and_validation_uses_its_original_domain():
    """参数: 无。返回: 无，主材料请求带固定输入，参考不带材料，核验分别传两个原始hash。"""
    run, _, binding = example()
    observed = []

    def endpoint(request):
        """参数: 真正HTTP请求。返回: 同一scope的Java回执，同时记录外发请求体。"""
        body = json.loads(request.content)
        observed.append((request.url.path, body))
        assert request.headers["X-Service-Token"] == "synthetic-service"
        if request.url.path.endswith("agent-authorizations"):
            assert request.headers["Authorization"] == "Bearer staff"
            key = (
                "materialGrant"
                if body["toolProfile"] == "MATERIAL_EXTRACT_V1"
                else "referenceGrant"
            )
            data = binding[key]
        else:
            data = {
                "basisHash": body["expectedBasisHash"],
                "validatedAt": datetime.now(UTC).isoformat(),
                "projectionVersion": "MATERIAL_INPUT_V1"
                if body["runId"] == str(run["run_id"])
                else "CASE_BRIEF_V1",
            }
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = MaterialClient(
            "https://business.test",
            "synthetic-service",
            http,
            object_origin="https://objects.test",
            object_bucket="private",
        )
        for role in ("MATERIAL", "REFERENCE"):
            part = {
                "role": role,
                "external_run_id": external_id(run["run_id"], role),
                "command_id": uuid4(),
                "expected_generation": 0,
            }
            await client.create(
                run, part, {"expectedCaseVersion": 1, "materialIds": ["2"]}, "Bearer staff"
            )
        await client.validate(run, binding)
    assert observed[0][1]["materialIds"] == ["2"] and observed[0][1]["expectedCaseVersion"] == 1
    assert "materialIds" not in observed[1][1] and "expectedCaseVersion" not in observed[1][1]
    assert [item[1]["expectedBasisHash"] for item in observed[2:]] == ["a" * 64, "b" * 64]


@pytest.mark.parametrize("change", ["identity", "hash", "object", "omitted-null"])
async def test_read_decision_rejects_wrong_or_incomplete_original(change):
    """参数: 错误身份、hash、对象版或漏null字段。返回: 无，固定原件描述任一不匹配都不得下载。"""
    run, source, binding = example()
    data = {**binding["materialGrant"], **source, "readUrl": "never-used"}
    if change == "identity":
        data["actorId"] = "8"
    elif change == "hash":
        data["sourceHash"] = "c" * 64
    elif change == "object":
        data["objectVersionId"] = "other"
    else:
        del data["replacesMaterialId"]

    def endpoint(request):
        """参数: 取件请求。返回: 含一个受控错误的原件许可。"""
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = MaterialClient(
            "https://business.test",
            "synthetic-service",
            http,
            object_origin="https://objects.test",
            object_bucket="private",
        )
        with pytest.raises(AppError):
            await client.read(run, binding, source)


@pytest.mark.parametrize(
    "url",
    [
        "https://foreign.test/private/a?versionId=fixed-v1",
        "https://objects.test/other/a?versionId=fixed-v1",
        "https://objects.test/private/a?versionId=wrong",
    ],
)
async def test_untrusted_object_url_never_leaves_process(url):
    """参数: 非授权来源、桶或对象版本。返回: 无，恶意取件地址在任何网络外发前拒绝。"""
    _, source, _ = example()
    calls = []

    def endpoint(request):
        """参数: 意外外发。返回: 失败；此测试不应该调用。"""
        calls.append(request)
        return httpx.Response(500)

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = MaterialClient(
            "https://business.test",
            "synthetic-service",
            http,
            object_origin="https://objects.test",
            object_bucket="private",
        )
        with pytest.raises(AppError) as failed:
            await client.download(
                {
                    **source,
                    "readUrl": url,
                    "urlExpiresAt": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
                }
            )
        assert failed.value.code == "MATERIAL_URL_INVALID"
    assert calls == []


async def test_download_is_bounded_and_does_not_forward_credentials():
    """参数: 无。返回: 无，正确hash才能取得原字节；对象请求不携带员工或Java服务凭据。"""
    _, source, _ = example()

    def endpoint(request):
        """参数: 固定版本GET。返回: 可验证的合成原件字节。"""
        assert "Authorization" not in request.headers and "X-Service-Token" not in request.headers
        return httpx.Response(200, content=b"PNG", headers={"content-type": "image/png"})

    permit = {
        **source,
        "readUrl": "https://objects.test/private/a?versionId=fixed-v1",
        "urlExpiresAt": (datetime.now(UTC) + timedelta(seconds=30)).isoformat(),
    }
    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = MaterialClient(
            "https://business.test",
            "synthetic-service",
            http,
            object_origin="https://objects.test",
            object_bucket="private",
        )
        assert await client.download(permit) == b"PNG"
        with pytest.raises(AppError) as failed:
            await client.download({**permit, "sourceSize": 2})
        assert failed.value.code == "MATERIAL_SIZE_INVALID"


@pytest.mark.parametrize(
    "change", ["material-stale", "reference-stale", "missing-field", "wrong-version"]
)
async def test_current_view_needs_both_permissions_and_exact_original(change):
    """参数: 任一域过期、引用失权或原件版本不符。返回: 无，不能用另一域的许可展示报告或PNG。"""
    run, source, binding = example()

    def endpoint(request):
        """参数: 当前JWT查看请求。返回: 主材料及参考各自的真实形状许可。"""
        assert request.headers["Authorization"] == "Bearer staff"
        if "/agent-materials/" in request.url.path:
            assert json.loads(request.content)["allowHistorical"] is False
            data = {
                **binding["materialGrant"],
                "status": "STALE" if change == "material-stale" else "CURRENT",
                "allowedMaterials": [
                    {
                        "materialId": "2",
                        "sourceHash": source["sourceHash"],
                        "objectVersionId": "other" if change == "wrong-version" else "fixed-v1",
                        "viewMode": "CURRENT",
                        "currentTechnicalStatus": "READY",
                        "currentReviewStatus": "USABLE",
                    }
                ],
            }
        else:
            data = {
                **binding["referenceGrant"],
                "basisHash": "b" * 64,
                "freshness": "STALE" if change == "reference-stale" else "CURRENT",
                "allowedFields": []
                if change == "missing-field"
                else [{"sourceKey": "DEVICE:1", "fieldPath": "device.serialNo"}],
            }
        return httpx.Response(200, json={"code": "SUCCESS", "data": data})

    async with httpx.AsyncClient(transport=httpx.MockTransport(endpoint)) as http:
        client = MaterialClient(
            "https://business.test",
            "synthetic-service",
            http,
            object_origin="https://objects.test",
            object_bucket="private",
        )
        with pytest.raises(AppError) as failed:
            await client.view(run, binding, "Bearer staff")
    assert failed.value.code in {"MATERIAL_BASIS_CHANGED", "MATERIAL_VIEW_DENIED"}
