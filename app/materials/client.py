"""材料和单据各用自己的 Java 授权；对象下载只接受核准的固定版本。"""

import hashlib
import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid5

import httpx

from app.clients.business_client import BusinessClient
from app.clients.java_http import JavaClientError, bearer_header, positive_id, post_java
from app.errors import AppError

SOURCE_FIELDS = (
    "materialId",
    "materialType",
    "sourceKind",
    "objectVersionId",
    "sourceHash",
    "sourceSize",
    "mediaType",
    "reviewStatus",
    "replacesMaterialId",
)
MAX_BYTES = 5 * 1024 * 1024


def dated(value):
    """参数: Java 带时区的时间。返回: 可比较的 UTC 时间；不接受缺时区或畸形回执。"""
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is None:
            raise ValueError("timezone")
        return result.astimezone(UTC)
    except (TypeError, ValueError) as error:
        raise JavaClientError(
            "MATERIAL_PROTOCOL_INVALID", "Java 回执时间格式不完整", 502
        ) from error


def external_id(run_id, role):
    """参数: 父任务号和授权分项。返回: 主材料任务号或固定的单据子任务号。"""
    return (
        str(run_id) if role == "MATERIAL" else str(uuid5(UUID(str(run_id)), "delivery-reference"))
    )


def check_identity(receipt, run, run_id):
    """参数: Java 回执、本人父任务和实际 Java 任务号。返回: 无，逐项确认同一人同一案。"""
    expected = {
        "runId": str(run_id),
        "caseId": run["case_id"],
        "tenantId": run["tenant_id"],
        "companyId": run["company_id"],
        "actorId": run["actor_id"],
    }
    if any(str(receipt.get(key)) != str(value) for key, value in expected.items()):
        raise JavaClientError("MATERIAL_SCOPE_MISMATCH", "材料回执不属于本人这笔案件", 502)


def check_source(source, *, product=True):
    """参数: Java 固定原件描述。返回: 无，限制当前流程只识读一至三份小型标签原件。"""
    if any(key not in source for key in SOURCE_FIELDS):
        raise JavaClientError("MATERIAL_PROTOCOL_INVALID", "原件描述缺少固定字段", 502)
    positive_id(source["materialId"])
    if product and source["materialType"] != "NAMEPLATE":
        raise AppError("MATERIAL_TYPE_UNSUPPORTED", "当前流程只支持药品外盒标签 NAMEPLATE 材料", 422)
    if type(source["sourceSize"]) is not int or not 0 < source["sourceSize"] <= (
        MAX_BYTES if product else 20 * 1024 * 1024
    ):
        raise AppError("MATERIAL_SIZE_INVALID", "每份标签原件必须在 5 MiB 以内", 422)
    if source["mediaType"] not in {"image/png", "image/jpeg", "application/pdf"}:
        raise AppError("MATERIAL_TYPE_UNSUPPORTED", "标签只支持 PNG、JPEG 或 PDF", 422)
    if (
        not isinstance(source["sourceHash"], str)
        or not re.fullmatch(r"[0-9a-f]{64}", source["sourceHash"])
        or not isinstance(source["objectVersionId"], str)
        or not source["objectVersionId"]
    ):
        raise JavaClientError("MATERIAL_PROTOCOL_INVALID", "原件摘要或对象版本无效", 502)


class MaterialClient:
    """每个方法对应一次真实 Java 请求或一次受限对象下载，不在网络层补发未知操作。"""

    def __init__(self, base_url, service_token, http, *, object_origin, object_bucket):
        """参数: Business 地址、服务凭据、HTTP连接及私有对象来源。返回: 无，固定网络边界。"""
        self.base_url = base_url.rstrip("/")
        self.service_token, self.http = service_token, http
        self.object_origin, self.object_bucket = object_origin.rstrip("/"), object_bucket
        self.business = BusinessClient(base_url, service_token, http)

    def headers(self, run, authorization=None):
        """参数: 原任务和可选的当前员工登录。返回: 本次请求的服务追踪及员工身份头。"""
        headers = {"X-Service-Token": self.service_token, "X-Trace-Id": run["trace_id"]}
        if authorization is not None:
            headers.update(
                Authorization=bearer_header(authorization),
                **{"X-Company-Id": positive_id(run["company_id"])},
            )
        return headers

    async def create(self, run, part, form, authorization):
        """参数: 原任务、已登记授权分项、固定输入及本人登录。返回: 一份已核对的授权回执。"""
        body = {
            "runId": str(part["external_run_id"]),
            "commandId": str(part["command_id"]),
            "toolProfile": "MATERIAL_EXTRACT_V1" if part["role"] == "MATERIAL" else "CASE_BRIEF_V1",
            "expectedGrantGeneration": part["expected_generation"],
        }
        if part["role"] == "MATERIAL":
            body.update(
                expectedCaseVersion=form["expectedCaseVersion"], materialIds=form["materialIds"]
            )
        data = await post_java(
            self.http,
            f"{self.base_url}/api/business/aftersale-cases/{run['case_id']}/agent-authorizations",
            body,
            self.headers(run, authorization),
            service="BUSINESS",
        )
        self.check_grant(data, run, part, form)
        return data

    async def lookup(self, run, part, form):
        """参数: 本地登记的原申请。返回: Java 此刻仍允许读回的回执；过期或撤销错误直接传回。"""
        data = await post_java(
            self.http,
            self.base_url + "/internal/business/agent-authorizations/lookup",
            {"runId": str(part["external_run_id"]), "commandId": str(part["command_id"])},
            self.headers(run),
            service="BUSINESS",
        )
        self.check_grant(data, run, part, form)
        return data

    def check_grant(self, data, run, part, form):
        """参数: 单份签发回执及原申请。返回: 无，确认范围、代次和材料清单均与本次请求相同。"""
        check_identity(data, run, part["external_run_id"])
        profile = "MATERIAL_EXTRACT_V1" if part["role"] == "MATERIAL" else "CASE_BRIEF_V1"
        try:
            UUID(data["grantId"])
        except (TypeError, ValueError, KeyError) as error:
            raise JavaClientError("MATERIAL_PROTOCOL_INVALID", "授权号无效", 502) from error
        if (
            data.get("toolProfile") != profile
            or data.get("generation") != part["expected_generation"] + 1
        ):
            raise JavaClientError("GRANT_SCOPE_MISMATCH", "授权用途或代次不属于原申请", 502)
        dated(data.get("expiresAt"))
        if data.get("status") != "ACTIVE":
            raise JavaClientError("GRANT_NOT_ACTIVE", "原授权当前不可执行", 403)
        if part["role"] == "MATERIAL":
            scope = data.get("materialScope", {})
            sources = scope.get("materials")
            if (
                data.get("projectionVersion") != "MATERIAL_INPUT_V1"
                or not re.fullmatch(r"[0-9a-f]{64}", str(data.get("basisHash", "")))
                or scope.get("caseVersion") != form["expectedCaseVersion"]
                or not isinstance(sources, list)
                or [s.get("materialId") for s in sources] != form["materialIds"]
            ):
                raise JavaClientError(
                    "MATERIAL_SCOPE_MISMATCH", "材料清单或案件版本与原申请不同", 502
                )
            for source in sources:
                check_source(source, product=False)

    async def state(self, run, role, authorization):
        """参数: 原任务、分项及本人当前登录。返回: 可用于续权或撤销的真实最新代次元数据。"""
        run_id = external_id(run["run_id"], role)
        data = await post_java(
            self.http,
            f"{self.base_url}/api/business/aftersale-cases/{run['case_id']}/agent-authorization-state",
            {"runId": run_id},
            self.headers(run, authorization),
            service="BUSINESS",
        )
        profile = "MATERIAL_EXTRACT_V1" if role == "MATERIAL" else "CASE_BRIEF_V1"
        if (
            data.get("runId") != run_id
            or str(data.get("caseId")) != run["case_id"]
            or data.get("toolProfile") != profile
            or type(data.get("latestGeneration")) is not int
            or data["latestGeneration"] < 1
        ):
            raise JavaClientError("GRANT_SCOPE_MISMATCH", "最新授权状态不属于原任务", 502)
        UUID(data["latestGrantId"])
        dated(data.get("expiresAt"))
        return data

    async def reference_tool(self, run, grant, code, operation, basis):
        """参数: 父任务、单据授权、固定只读工具、操作号及单据摘要。返回: Java 原始事实回执。"""
        return await self.business.tool(
            code, grant["runId"], grant["grantId"], operation, basis, run["trace_id"]
        )

    async def validate(self, run, binding):
        """参数: 父任务和双域绑定。返回: 两份核验时间中较早的时间；组合摘要永不发送到Java。"""
        observed = []
        for key, basis_key, projection in (
            ("materialGrant", "materialBasisHash", "MATERIAL_INPUT_V1"),
            ("referenceGrant", "referenceBasisHash", "CASE_BRIEF_V1"),
        ):
            grant = binding[key]
            data = await self.business.validate_basis(
                grant["runId"], grant["grantId"], binding[basis_key], run["trace_id"]
            )
            if data.get("projectionVersion") != projection:
                raise JavaClientError("MATERIAL_PROTOCOL_INVALID", "依据核验返回了错误投影", 502)
            observed.append(dated(data["validatedAt"]))
        return min(observed)

    async def read(self, run, binding, source):
        """参数: 已获执行权的任务、材料授权和固定原件。返回: 本次短时取件许可，不写数据库。"""
        grant = binding["materialGrant"]
        data = await post_java(
            self.http,
            self.base_url + "/internal/business/agent-materials/read-decisions",
            {
                "runId": grant["runId"],
                "grantId": grant["grantId"],
                "expectedBasisHash": binding["materialBasisHash"],
                "materialId": source["materialId"],
            },
            self.headers(run),
            service="BUSINESS",
        )
        check_identity(data, run, run["run_id"])
        if (
            data.get("grantId") != grant["grantId"]
            or data.get("basisHash") != binding["materialBasisHash"]
            or data.get("projectionVersion") != "MATERIAL_INPUT_V1"
            or any(key not in data or data[key] != source[key] for key in SOURCE_FIELDS)
        ):
            raise JavaClientError("MATERIAL_SCOPE_MISMATCH", "取件许可与固定原件不一致", 502)
        return data

    async def download(self, permit):
        """参数: 本次已核对的取件许可。返回: 长度与摘要都匹配的原件字节，不跟随重定向。"""
        origin, address = urlsplit(self.object_origin), urlsplit(permit["readUrl"])
        if (
            origin.scheme not in {"http", "https"}
            or not origin.hostname
            or origin.path not in {"", "/"}
            or origin.query
            or origin.fragment
            or (address.scheme, address.hostname, address.port)
            != (origin.scheme, origin.hostname, origin.port)
            or address.username
            or address.password
            or address.fragment
            or not self.object_bucket
            or not address.path.startswith("/" + self.object_bucket + "/")
            or parse_qs(address.query).get("versionId") != [permit["objectVersionId"]]
        ):
            raise AppError("MATERIAL_URL_INVALID", "原件地址必须属于固定桶与授权对象版本", 502)
        expires = dated(permit.get("urlExpiresAt"))
        if not datetime.now(UTC) < expires <= datetime.now(UTC) + timedelta(seconds=65):
            raise AppError("MATERIAL_URL_EXPIRED", "原件短时读取许可已过期", 409)
        content = bytearray()
        try:
            async with self.http.stream(
                "GET",
                permit["readUrl"],
                headers={"Accept-Encoding": "identity"},
                follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise AppError("MATERIAL_DOWNLOAD_FAILED", "原件下载未成功", 503)
                if response.headers.get("content-type", "").split(";", 1)[0] != permit["mediaType"]:
                    raise AppError("MATERIAL_FORMAT_INVALID", "原件响应媒体类型与许可不一致", 502)
                async for block in response.aiter_bytes():
                    content.extend(block)
                    if len(content) > min(MAX_BYTES, permit["sourceSize"]):
                        raise AppError("MATERIAL_SIZE_INVALID", "原件下载超过固定上限", 422)
        except httpx.RequestError as error:
            raise AppError("MATERIAL_DOWNLOAD_FAILED", "无法完成固定原件下载", 503) from error
        raw = bytes(content)
        if (
            len(raw) != permit["sourceSize"]
            or hashlib.sha256(raw).hexdigest() != permit["sourceHash"]
        ):
            raise AppError("MATERIAL_BASIS_CHANGED", "下载内容与固定原件摘要不符", 409)
        return raw

    async def view(self, run, binding, authorization):
        """参数: 原任务、双域绑定及当前本人登录。返回: 无；材料和引用字段此刻都可见才通过。"""
        sources = binding["materialScope"]["materials"]
        material = await post_java(
            self.http,
            self.base_url + "/internal/business/agent-materials/view-decisions",
            {
                "runId": str(run["run_id"]),
                "expectedBasisHash": binding["materialBasisHash"],
                "materialIds": [s["materialId"] for s in sources],
                "allowHistorical": False,
            },
            self.headers(run, authorization),
            service="BUSINESS",
        )
        check_identity(material, run, run["run_id"])
        reference = await self.business.view(
            binding["referenceGrant"]["runId"],
            run["case_id"],
            run["company_id"],
            authorization,
            binding["referenceBasisHash"],
            run["trace_id"],
        )
        check_identity(reference, run, binding["referenceGrant"]["runId"])
        if material.get("status") == "STALE" or reference.get("freshness") == "STALE":
            raise AppError("MATERIAL_BASIS_CHANGED", "材料或单据依据已变化，请另开任务", 409)
        allowed = material.get("allowedMaterials")
        if (
            material.get("status") != "CURRENT"
            or reference.get("freshness") != "CURRENT"
            or material.get("basisHash") != binding["materialBasisHash"]
            or reference.get("basisHash") != binding["referenceBasisHash"]
            or material.get("toolProfile") != "MATERIAL_EXTRACT_V1"
            or material.get("projectionVersion") != "MATERIAL_INPUT_V1"
            or not isinstance(allowed, list)
            or len(allowed) != len(sources)
        ):
            raise AppError("MATERIAL_VIEW_DENIED", "当前未取得完整的材料与单据查看许可", 403)
        for source in sources:
            matches = [item for item in allowed if item.get("materialId") == source["materialId"]]
            if len(matches) != 1 or any(
                matches[0].get(key) != value
                for key, value in {
                    "sourceHash": source["sourceHash"],
                    "objectVersionId": source["objectVersionId"],
                    "viewMode": "CURRENT",
                    "currentTechnicalStatus": "READY",
                }.items()
            ):
                raise AppError("MATERIAL_VIEW_DENIED", "当前材料许可与原件不一致", 403)
        fields = {
            (item.get("sourceKey"), item.get("fieldPath")) for item in reference["allowedFields"]
        }
        if any(
            (fact["sourceKey"], fact["fieldPath"]) not in fields
            for fact in binding["referenceReceipt"]["facts"]
        ):
            raise AppError("MATERIAL_VIEW_DENIED", "当前无权查看本次使用的全部单据字段", 403)

    async def revoke(self, run, grant):
        """参数: 父任务和已经核准归属的一份授权。返回: 无，Java 确认撤销成功。"""
        await self.business.revoke(grant["runId"], grant["grantId"], run["trace_id"])
