"""知识服务的 Java 和对象存储接口。Java 决定资料归属，MinIO 只负责交付已指定版本的原件。"""

import asyncio
import hashlib
import re
from datetime import UTC, datetime
from urllib.parse import parse_qs, unquote, urlsplit
from uuid import UUID, uuid4

import httpx

from app.clients.java_http import bearer_header
from app.errors import AppError
from app.knowledge.settings import KnowledgeSettings, digest, index_config, strict_json
from app.knowledge.vectors import KnowledgeVectors


def numeric_id(value: object) -> bool:
    """参数: Java 业务编号。返回: 是否为可表示成 Java 正 long 的十进制字符串。"""
    return (
        isinstance(value, str)
        and bool(re.fullmatch(r"[1-9][0-9]{0,18}", value))
        and (int(value) <= 2**63 - 1)
    )


def build_uuid(value: object) -> str:
    """参数: 内部构建号。返回: 经过验证的小写 UUID，用它构造固定 Java 路径。"""
    try:
        if str(UUID(str(value))) == value:
            return value
    except (TypeError, ValueError):
        pass
    raise AppError("BUILD_ID_INVALID", "构建编号无效", 422)


def valid_hash(value: object) -> bool:
    """参数: 来源、案件或知识范围摘要。返回: 是否是协议约定的小写 SHA256。"""
    return isinstance(value, str) and bool(re.fullmatch(r"[0-9a-f]{64}", value))


def dated(value) -> datetime:
    """参数: Java 核验时刻或下载链接到期时刻。返回: 带时区的日期时间。"""
    try:
        result = datetime.fromisoformat(value)
        if result.tzinfo is not None:
            return result
    except (ValueError, TypeError):
        pass
    raise AppError("KNOWLEDGE_PROTOCOL_INVALID", "Java 回执缺少有效且带时区的时间", 502)


def check_manifest(scope: dict, run: dict) -> None:
    """参数: Java 给出的完整文档清单和任务。返回: 无；清单不完整或指向其他案件就停止检索。"""
    # 兼容两种明确的案件投影，仍必须与本次Java签发的授权配置完全一致。
    profile = run.get("tool_profile", "CASE_KNOWLEDGE_V1")
    if profile not in {"CASE_KNOWLEDGE_V1", "SIMPLE_CASE_KNOWLEDGE_V1", "CORE_DIAGNOSIS_V1"}:
        raise AppError("KNOWLEDGE_SCOPE_MISMATCH", "当前授权没有知识工具", 403)
    # 诊断只读客服诊断指引，不能因为共用RAG就把其他用途或技师资料开放给客服。
    purposes = (
        ("DIAGNOSIS_GUIDE",)
        if profile == "CORE_DIAGNOSIS_V1"
        else ("MATERIAL_GUIDE", "SERVICE_EXPLANATION")
    )
    # 1. 岗位可办本案件不等于可读全部知识；先确认 Java 确实按这次授权、案件和商品型号划定范围。
    if (
        any(
            scope.get(key) != str(run[col])
            for key, col in (
                ("tenantId", "tenant_id"),
                ("companyId", "company_id"),
                ("caseId", "case_id"),
            )
        )
        or scope.get("toolProfile") != profile
    ):
        raise AppError("KNOWLEDGE_SCOPE_MISMATCH", "知识范围与办理人或案件不符", 403)
    if scope.get("basisHash") != run["basis_hash"]:
        raise AppError("BASIS_CHANGED", "案件依据已变更，请重新调查", 409)
    items = scope.get("manifest")
    if (
        not numeric_id(scope.get("modelId"))
        or not valid_hash(scope.get("knowledgeScopeHash"))
        or not isinstance(items, list)
        or len(items) > 200
        or not isinstance(scope.get("modelCode"), str)
        or not scope["modelCode"]
    ):
        raise AppError("KNOWLEDGE_MANIFEST_INVALID", "知识范围缺少型号、摘要或完整版本清单", 502)
    # 2. 逐篇核对构建号、整套片段摘要及跨公司共享版本；限额针对完整范围，不能截取前几篇冒充全部。
    for item in items:
        if not isinstance(item, dict):
            raise AppError("KNOWLEDGE_MANIFEST_INVALID", "已发布版本清单格式错误", 502)
        build_uuid(item.get("buildId"))
        index_config(item.get("indexProfile"))
        share = item.get("shareControlVersion")
        if (
            not all(numeric_id(item.get(k)) for k in ("documentId", "versionId", "ownerCompanyId"))
            or not all(
                valid_hash(item.get(k))
                for k in ("sourceHash", "normalizedHash", "chunkManifestHash")
            )
            or type(item.get("chunkCount")) is not int
            or not 1 <= item["chunkCount"] <= 256
            or type(item.get("versionNo")) is not int
            or item["versionNo"] <= 0
            or not all(isinstance(item.get(k), str) and item[k] for k in ("title", "documentCode"))
            or item.get("purpose") not in purposes
            or item.get("audience") != "SERVICE_DESK"
            or "shareControlVersion" not in item
            or (share is not None and (type(share) is not int or share < 1))
            or (item["ownerCompanyId"] != scope["companyId"] and share is None)
        ):
            raise AppError(
                "KNOWLEDGE_MANIFEST_INVALID", "知识版本缺少完整构建或有效的共享范围", 502
            )
    if (
        any(
            len({item[k] for item in items}) != len(items)
            for k in ("documentId", "versionId", "buildId")
        )
        or items != sorted(items, key=lambda row: int(row["documentId"]))
        or sum(item["chunkCount"] for item in items) > 4096
    ):
        raise AppError("KNOWLEDGE_MANIFEST_INVALID", "授权目录包含重复、乱序或过多片段", 502)
    # 3. 整份资料清单参与摘要。未命中的资料若被撤回或切换了版本，范围也会变化。
    # 范围清单不能为配合新索引而删掉旧资料。Java保留全部许可，检索主线再检查是否全量就绪。
    expected = "KB_BAILIAN_HYBRID_V2" if not items else "KB_BAILIAN_V1"
    if items and all(item["indexProfile"] == "KB_TEXT_V1" for item in items):
        expected = "KB_TEXT_V1"
    if any(item["indexProfile"] == "KB_BAILIAN_HYBRID_V2" for item in items):
        expected = "KB_BAILIAN_HYBRID_V2"
    if scope.get("indexProfile") != expected or scope.get("indexConfig") != index_config(expected):
        raise AppError("INDEX_PROFILE_MISMATCH", "知识清单和冻结的向量协议不符", 502)
    digest_fields = {
        key: scope[key]
        for key in (
            "tenantId",
            "companyId",
            "modelId",
            "toolProfile",
            "manifest",
            "indexConfig",
            "indexProfile",
        )
    }
    digest_fields.update(
        hashContract="KNOWLEDGE_SCOPE_V1",
        audience="SERVICE_DESK",
        purposes=["MATERIAL_GUIDE", "SERVICE_EXPLANATION"],
    )
    if profile == "CORE_DIAGNOSIS_V1":
        # Java CoreSnapshotService对这一组固定字段计算摘要；时间和basisHash不参与知识目录摘要。
        digest_fields = {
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
    if digest(digest_fields) != scope["knowledgeScopeHash"]:
        raise AppError("KNOWLEDGE_MANIFEST_INVALID", "完整目录与 Java 的知识摘要不一致", 502)
    dated(scope.get("validatedAt"))


class KnowledgeIO(KnowledgeVectors):
    """访问 Java 和 MinIO 的固定接口。Worker 与案件查询共用，向量操作见 vectors.py。"""

    def __init__(
        self,
        config: KnowledgeSettings,
        base_url: str,
        service_token: str,
        http: httpx.AsyncClient,
        external: httpx.AsyncClient,
        objects: httpx.AsyncBaseTransport,
    ) -> None:
        """参数: 知识配置、Java 地址和凭据、Java/模型连接、独立的对象传输连接。返回: 无。"""
        super().__init__(config, external)
        self.base: str = base_url.rstrip("/")
        self.token: str = service_token
        # http 是 HTTPX 客户端，负责请求 Java；objects 是 HTTPX 传输对象，负责下载原件。
        # http 由 Worker/API 调用方创建后转传，objects 由 settings.open_knowledge 创建。
        self.http: httpx.AsyncClient = http
        self.objects: httpx.AsyncBaseTransport = objects

    async def _java(self, route, payload, trace=None, *, employee=None, company=None):
        """参数: 固定路由、请求和凭据。返回: 已检查 HTTP 状态和业务码的 data 对象。"""
        headers = {"X-Service-Token": self.token, "X-Trace-Id": trace or str(uuid4())}
        if employee is not None:
            headers.update({"Authorization": bearer_header(employee), "X-Company-Id": str(company)})
        # 大资料范围也要完整接收，避免只读半份清单就发放检索权限；错误中不带 URL 或响应正文。
        try:
            async with self.http.stream(
                "POST", self.base + route, json=payload, headers=headers, follow_redirects=False
            ) as response:
                raw = bytearray()
                async for block in response.aiter_bytes():
                    raw.extend(block)
                    if len(raw) > 2 * 1024 * 1024:
                        raise AppError(
                            "KNOWLEDGE_RESPONSE_TOO_LARGE", "Java 返回的知识范围过大", 502
                        )
                reply = strict_json(raw)
        except httpx.HTTPError:
            raise AppError(
                "BUSINESS_UNAVAILABLE", "暂时不能确认 Java 知识授权或构建回执", 503
            ) from None
        except (ValueError, UnicodeError):
            raise AppError("KNOWLEDGE_PROTOCOL_INVALID", "Java 没有返回完整知识回执", 502) from None
        if not isinstance(reply, dict):
            raise AppError("KNOWLEDGE_PROTOCOL_INVALID", "Java 知识回执格式错误", 502)
        if not response.is_success or reply.get("code") != "SUCCESS":
            code = reply.get("code")
            if (
                not isinstance(code, str)
                or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", code)
                or code == "SUCCESS"
            ):
                code = "KNOWLEDGE_REJECTED"
            raise AppError(
                code, "Java 未确认这次知识操作", response.status_code if response.is_error else 502
            )
        data = reply.get("data")
        if not isinstance(data, dict):
            raise AppError("KNOWLEDGE_PROTOCOL_INVALID", "Java 缺少知识业务数据", 502)
        return data

    async def source(self, command: dict) -> dict:
        """参数: Java 投递的固定构建引用。返回: 这次允许读取的原件版本及一次短时下载地址。"""
        build = build_uuid(command["buildId"])
        data = await self._java(f"/internal/business/knowledge-builds/{build}/source-decisions", {})
        # 命令只给出引用，真正的租户、文件大小、对象版本和 URL 一律从固定 Java 接口获取。
        for key in ("documentId", "versionId", "buildId", "sourceHash", "indexProfile"):
            if key not in command or command[key] != data.get(key):
                raise AppError("BUILD_SOURCE_MISMATCH", "Java 签发的原件不属于当前构建", 409)
        if (
            not all(
                numeric_id(data.get(k))
                for k in ("tenantId", "documentId", "versionId", "ownerCompanyId", "modelId")
            )
            or not valid_hash(data.get("sourceHash"))
            or data.get("indexConfig") != index_config(data["indexProfile"])
            or type(data.get("sourceSize")) is not int
            or not 1 <= data["sourceSize"] <= 2 * 1024 * 1024
            or data.get("mediaType") not in ("text/markdown", "text/plain")
            or type(data.get("versionNo")) is not int
            or data["versionNo"] < 1
            or not all(
                isinstance(data.get(k), str) and 0 < len(data[k]) <= limit
                for k, limit in (
                    ("documentCode", 64),
                    ("title", 200),
                    ("modelCode", 64),
                    ("objectVersionId", 1024),
                    ("readUrl", 16384),
                )
            )
            or not all(
                isinstance(data.get(k), str) and re.fullmatch("[A-Z_]{1,32}", data[k])
                for k in ("purpose", "audience")
            )
        ):
            raise AppError(
                "KNOWLEDGE_SOURCE_PROTOCOL_INVALID", "原件来源、索引规则或版本字段不完整", 502
            )
        static = {k: v for k, v in data.items() if k not in ("taskHash", "readUrl", "urlExpiresAt")}
        if digest(static) != data.get("taskHash"):
            raise AppError("BUILD_TASK_HASH_MISMATCH", "固定构建字段与 Java 任务摘要不符", 409)
        dated(data.get("urlExpiresAt"))
        return data

    async def download(self, source: dict) -> bytes:
        """从 MinIO 下载 Java 核准的那一个文件版本。

        参数: source 是 source() 返回的字典，含 readUrl、对象版本、原件大小及 SHA256。
        返回: 通过全部校验的完整文件字节 bytes；网络中断不会返回半份文档。
        """
        # 1、下载地址必须属于配置的对象服务器/桶、固定版本且尚未过期；不能任意请求外部地址。
        self._check_download_address(source)
        # 2、直接发送 GET，检查响应版本和长度，再流式收取完整原件。
        # bytearray 是 Python 自带的可追加字节容器，文件分批到达时逐批收集。
        raw = bytearray()
        try:
            # asyncio.timeout 限制整次下载最多 45 秒，防止长时间等待占住当前构建。
            async with asyncio.timeout(45):
                # objects 是启动时创建的 HTTPX 独立传输连接，输入为 GET 请求，输出为 HTTP 响应。
                # 直接使用传输层不会跟随重定向，也不会附带请求 Java 的服务凭据。
                response = await self.objects.handle_async_request(
                    httpx.Request("GET", source["readUrl"], headers={"Accept-Encoding": "identity"})
                )
                try:
                    if response.status_code != 200:
                        raise AppError(
                            "KNOWLEDGE_SOURCE_UNAVAILABLE", "指定版本的原件暂时不可读", 503
                        )
                    # 同一路径可能有多个版本，必须收到 Java 核准的那个版本的原始字节。
                    if (
                        response.headers.get("x-amz-version-id") != source["objectVersionId"]
                        or response.headers.get("content-encoding", "identity") != "identity"
                    ):
                        raise AppError(
                            "KNOWLEDGE_OBJECT_VERSION_MISMATCH", "对象版本或传输编码不匹配", 409
                        )
                    size = response.headers.get("content-length")
                    if size is not None and size != str(source["sourceSize"]):
                        raise AppError(
                            "KNOWLEDGE_SOURCE_SIZE_MISMATCH", "对象字节数与所选版本不符", 409
                        )
                    # aiter_raw 来自 HTTPX，逐批返回未解压的字节；任何一批超限都立即拒绝。
                    async for part in response.aiter_raw():
                        if len(raw) + len(part) > source["sourceSize"]:
                            raise AppError(
                                "KNOWLEDGE_SOURCE_TOO_LARGE", "原件超过已核实的字节数", 422
                            )
                        raw.extend(part)
                finally:
                    # 无论成功、超限还是版本不符，都释放本次响应占用的连接。
                    await response.aclose()
        except (httpx.HTTPError, TimeoutError):
            raise AppError(
                "KNOWLEDGE_SOURCE_UNAVAILABLE", "对象传输未完成，未采用部分文档", 503
            ) from None
        # 3、对完整字节计算 SHA256。地址和长度相同也可能内容不同，因此必须与 Java 原件摘要一致。
        if (
            len(raw) != source["sourceSize"]
            or hashlib.sha256(raw).hexdigest() != source["sourceHash"]
        ):
            raise AppError("SOURCE_HASH_MISMATCH", "下载内容与所选文档版本不一致", 409)
        return bytes(raw)

    def _check_download_address(self, source: dict) -> None:
        """参数: Java 来源决定。返回: 无；跨桶、跨服务器、过期或未固定版本的链接一律拒绝。"""
        origin = urlsplit(self.config.object_origin)
        remaining = (dated(source["urlExpiresAt"]) - datetime.now(UTC)).total_seconds()
        try:
            parsed = urlsplit(source["readUrl"])
            args = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
            path = unquote(parsed.path)
            if not (
                parsed.scheme == origin.scheme
                and parsed.hostname == origin.hostname
                and (parsed.port or (443 if parsed.scheme == "https" else 80))
                == (origin.port or (443 if origin.scheme == "https" else 80))
                and parsed.username is None
                and parsed.password is None
                and not parsed.fragment
                and path.startswith("/" + self.config.object_bucket + "/")
                and "\\" not in path
                and "\x00" not in path
                and not any(part in (".", "..") for part in path.split("/"))
                and args.get("versionId") == [source["objectVersionId"]]
                and args.get("X-Amz-Expires") == ["60"]
                and len(args.get("X-Amz-Signature", [])) == 1
                and valid_hash(args["X-Amz-Signature"][0])
                and 0 < remaining <= 65
            ):
                raise ValueError
        except (ValueError, KeyError):
            raise AppError(
                "KNOWLEDGE_SOURCE_URL_INVALID", "下载地址与获准读取的桶、对象版本或时限不符", 503
            ) from None

    async def report(self, payload: dict) -> None:
        """参数: 已保存的 READY 或 FAILED 结果及命令引用。返回: 无，Java 确认后才算回报完成。"""
        if payload.get("status") not in {"READY", "FAILED"}:
            raise AppError("KNOWLEDGE_REPORT_INVALID", "仅可回报已确认的构建结果", 422)
        build = build_uuid(payload["buildId"])
        reply = await self._java(
            f"/internal/business/knowledge-builds/{build}/reports",
            {k: v for k, v in payload.items() if k != "buildId"},
        )
        # Java 会回显收到的任务、版本和终态。超时重发也应得到同一份确认，不接受空回执或别案回执。
        if reply.get("accepted") is not True or any(
            reply.get(key) != payload[key]
            for key in ("buildId", "documentId", "versionId", "status")
        ):
            raise AppError("KNOWLEDGE_REPORT_UNCONFIRMED", "Java 未明确确认本次构建结果", 502)

    async def scope(self, run) -> dict:
        """参数: 已授权的同步调查或后台任务。返回: Java此刻许可的完整目录、型号和两个摘要。"""
        data = await self._java(
            "/internal/business/agent-knowledge/scopes",
            {
                "runId": str(run["run_id"]),
                "grantId": run["grant"]["grantId"],
                "expectedBasisHash": run["basis_hash"],
            },
            run["trace_id"],
        )
        check_manifest(data, run)
        return data

    async def validate_candidates(self, run, scope_hash, refs):
        """参数: 当前任务、知识摘要、最多 12 个版本/构建对。返回: 完整候选展示许可。"""
        if len(refs) > 12 or len({(x["versionId"], x["buildId"]) for x in refs}) != len(refs):
            raise AppError("KNOWLEDGE_CANDIDATE_INVALID", "候选版本重复或超出本次核对范围", 422)
        data = await self._java(
            "/internal/business/agent-knowledge/validations",
            {
                "runId": str(run["run_id"]),
                "grantId": run["grant"]["grantId"],
                "expectedBasisHash": run["basis_hash"],
                "expectedKnowledgeScopeHash": scope_hash,
                "candidates": refs,
            },
            run["trace_id"],
        )
        if (
            data.get("basisHash") != run["basis_hash"]
            or data.get("knowledgeScopeHash") != scope_hash
        ):
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "候选原文所依据的案件或资料范围已变", 409)
        allowed = data.get("allowedCandidates")
        if (
            not isinstance(allowed, list)
            or len(allowed) != len(refs)
            or any(ref not in allowed for ref in refs)
        ):
            raise AppError("KNOWLEDGE_CANDIDATE_DENIED", "Java 未授权全部候选资料", 403)
        dated(data.get("validatedAt"))
        return data

    async def validate_basis(self, run, scope_hash):
        """参数: 当前案件任务和知识范围摘要。返回: 发布/调用模型前，两个摘要仍有效的核验时间。"""
        data = await self._java(
            "/internal/business/agent-runs/validate-basis",
            {
                "runId": str(run["run_id"]),
                "grantId": run["grant"]["grantId"],
                "expectedBasisHash": run["basis_hash"],
                "expectedKnowledgeScopeHash": scope_hash,
            },
            run["trace_id"],
        )
        if (
            data.get("basisHash") != run["basis_hash"]
            or data.get("knowledgeScopeHash") != scope_hash
        ):
            raise AppError("KNOWLEDGE_SCOPE_CHANGED", "案件或资料版本已改变", 409)
        projection = (
            "SIMPLE_CASE_INVESTIGATION_V1"
            if run.get("tool_profile") == "SIMPLE_CASE_KNOWLEDGE_V1"
            else "CASE_BRIEF_V1"
        )
        if run.get("tool_profile") == "CORE_DIAGNOSIS_V1":
            projection = "CORE_CASE_ASSIST_V1"
        if data.get("projectionVersion") != projection:
            raise AppError("KNOWLEDGE_PROTOCOL_INVALID", "案件核验回执格式不匹配", 502)
        dated(data.get("validatedAt"))
        return data

    async def view(self, run, authorization, scope_hash, refs):
        """参数: 本人当前登录、任务、已冻结摘要及引用。返回: 此刻可见的引用或依据过期状态。"""
        data = await self._java(
            "/internal/business/agent-knowledge/view-decisions",
            {
                "runId": str(run["run_id"]),
                "caseId": str(run["case_id"]),
                "references": refs,
                "expectedBasisHash": run["basis_hash"] if scope_hash else None,
                "expectedKnowledgeScopeHash": scope_hash,
            },
            run["trace_id"],
            employee=authorization,
            company=run["company_id"],
        )
        if data.get("freshness") not in ("CURRENT", "STALE") or not isinstance(
            data.get("allowedReferences"), list
        ):
            raise AppError("VIEW_SCOPE_MISMATCH", "缺少当前员工的知识查看许可", 502)
        if data["freshness"] == "CURRENT" and scope_hash:
            if (
                data.get("basisHash") != run["basis_hash"]
                or data.get("knowledgeScopeHash") != scope_hash
            ):
                raise AppError("VIEW_SCOPE_MISMATCH", "知识查看许可不属于原调查", 502)
            allowed = data["allowedReferences"]
            if len(allowed) != len(refs) or any(r not in allowed for r in refs):
                raise AppError(
                    "KNOWLEDGE_REFERENCE_DENIED", "资料引用已不在本人当前查看范围内", 403
                )
        return data
