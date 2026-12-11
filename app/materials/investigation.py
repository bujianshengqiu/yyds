"""同步调查的材料工具：固定清单→读取标准页→视觉抄录→程序核对→原文来源。

这里只扩展同一张LangGraph，不创建另一套案件任务，也不写人工复核结论。
"""

import base64
import hashlib
import logging
import re
from datetime import UTC, datetime
from time import monotonic
from uuid import NAMESPACE_URL, UUID, uuid5

from app.clients.java_http import post_java
from app.errors import AppError
from app.materials.investigation_reading import compare_material, read_page
from app.tools.case_investigation import query_case_facts

logger = logging.getLogger("ai16.investigation")
PROFILE = "SIMPLE_CASE_MATERIALS_V1"
PROJECTION = "SIMPLE_MATERIAL_INPUT_V1"
RENDERER = "EXIF_RGB_PNG_PDF144_CAP_V1"


# 做材料的识读
async def read_case_materials(state: dict, runtime: dict) -> dict:
    """参数: 当前图状态和本人单案运行资源。返回: 本轮已核对的材料摘要，不改变任何案件状态。"""
    # 1、先确认本次明确选择过材料。同轮再次请求只回放结果，不再次花费视觉模型费用。
    # runtime 保存的是本轮案件的编号 身份 授权 模型的客户端
    # state LangGraph 执行过程中的结果保存
    # 在runtime中判断是否有预选材料和视觉模型对象
    if not runtime.get("materialIds") or not runtime.get("visionModel"):
        raise AppError("MATERIAL_NOT_ALLOWED", "本次没有开放材料识读", 403)
    # 判断本轮内存中是否已经有结果 如果有结果就直接使用 不再进行识读 缓存
    if state["materialResult"]:
        await recheck_materials(state, runtime)
        return material_tool_receipt(state["materialResult"])

    # 2、取得可信基准：先查办理进度；退款案件还查原系统退款申请时间，不能让图片提供基准。
    # 先取得待会需要进行比较的业务基准
    # 如果是药品外盒标签: 药品编码 生产批号
    # 如果是退款: 退款的进度 退款的申请时间
    business_receipts = {}
    if "read_handling_progress" not in state["toolResults"]:
        business_receipts["read_handling_progress"] = await query_case_facts(
            "read_handling_progress", state, runtime
        )
    fact_map = {item["fieldPath"]: item for item in state["evidence"]}
    if (
        fact_map["case.requestType"]["value"] == "RETURN_REFUND"
        and "read_refund_progress" not in state["toolResults"]
    ):
        business_receipts["read_refund_progress"] = await query_case_facts(
            "read_refund_progress", state, runtime
        )
    reference = trusted_reference(state)

    # 3、向Java申请本案固定材料清单。材料授权与业务授权分开，不能拿业务权限随意下载附件。
    # 向Java申请这多份固定材料的读取信息
    # Java返回的内容包含: 材料清单 材料的类型 对象的版本 原件的摘要 大小 人工审核状态 ...
    if state["toolCount"] >= runtime["maxToolCalls"]:
        raise AppError("TOOL_BUDGET_EXCEEDED", "调查工具次数已达上限，尚未读取材料", 422)
    state["toolCount"] += 1
    started = monotonic()
    if not state["materialGrant"]:
        state["materialGrant"] = await authorize_materials(state, runtime)
    else:
        # 后台任务已在本人提交时固定材料授权，Worker不保存或代用登录Token。
        await recheck_materials(state, runtime)

    # 4、逐份读取Java生成的标准页；先取齐并检查总页数，再发视觉请求，不截断多页证据。
    # 获取视觉模型真正要识读的图片 并且还要检查来源
    # Python中并没有直接访问MinIO进行下载 但是会请求Java返回图片的数据
    # Java那边会进行权限的校验，根据MySQL中记录的地址(ObjectKey)下载原件。
    # 下载原件 --> 格式的转换 --> 标准页(PNG) --> Base64和标准页元数据
    pages = await load_standard_pages(state, runtime)

    # 5、每页只抄可见内容。模型不接收期望SN或退款申请时间，程序随后绑定来源并比较。
    # 调用视觉模型进行逐页的识读
    items = []
    # 计数只描述形成当前材料结果的这次执行；完整检查点被恢复时保留原记录。
    call_stats = {"sent": 0, "replayed": 0}
    for material in state["materialGrant"]["materialScope"]["materials"]:
        candidates, page_descriptors = [], []
        for page, png in pages[str(material["materialId"])]:
            await recheck_materials(state, runtime)  # 先确认原授权信息与材料是否还有效
            logger.info("材料识读 runId=%s page=%s", runtime["runId"], page["pageNo"])
            # read_page 根据材料的类型拼装 Prompt 并且发送请求给视觉模型进行识读
            candidates.extend(
                await read_page(page, png, material["materialType"], runtime, call_stats=call_stats)
            )
            page_descriptors.append(page)
        items.append(
            {
                "materialId": str(material["materialId"]),
                "materialType": material["materialType"],
                "reviewStatus": material["reviewStatus"],
                "sourceHash": material["sourceHash"],
                "pages": page_descriptors,
                "candidates": candidates,
                "comparisons": compare_material(material, candidates, reference),
            }
        )

    # 6、先保存本轮状态。后台模式由图节点结束时将它写入检查点；同步模式只留在内存。
    # 原页仍按当前身份取得，不返回下载凭据，也不会自动改成人工审核通过。
    # 把识读的材料的结果交回给LangGraph的执行流程
    result = {
        "status": "READ",
        "items": items,
        "visionModelName": runtime["settings"].vision_model,
        "visionCalls": call_stats["sent"],
        "visionReplayCalls": call_stats["replayed"],
        "materialRunId": state["materialGrant"]["runId"],
        "materialBasisHash": state["materialGrant"]["basisHash"],
        "notice": "AI候选、定位框和程序对照均需人工查看原页；不会自动审核材料或确认退款。",
    }
    state["materialResult"] = result
    state["toolCalls"].append(
        {
            "toolName": "read_case_materials",
            "status": "SUCCEEDED",
            "observedAt": datetime.now(UTC).isoformat(),
            "durationMs": round((monotonic() - started) * 1000),
            "reused": False,
            "evidenceIds": [row["candidateId"] for item in items for row in item["candidates"]],
        }
    )
    receipt = material_tool_receipt(result)
    # 若模型先选材料，核对步骤会补查业务。把已核验的原回执一并交回，
    # 避免模型只看到E编号却没见到状态和金额，被迫再次请求已经查过的工具。
    # 这里是Java事实，不是视觉候选；图片、原文账户与授权凭据仍不进入聊天模型。
    receipt["supportingBusinessReceipts"] = business_receipts
    return receipt


def trusted_reference(state: dict) -> dict:
    """参数: 已核验Java事实列表。返回: 可比较药品和系统退款申请时间，保留原始字段来源。"""
    facts = {row["fieldPath"]: row for row in state["evidence"]}
    device = {"status": "UNAVAILABLE", "modelCode": None, "serialNumber": None, "sourceRefs": []}
    # 没有完整基准就明确未知，不能从图片、问题或另一件药品补一个看起来匹配的值。
    for field, output in (("case.modelCode", "modelCode"), ("case.serialNo", "serialNumber")):
        row = facts.get(field)
        if row and isinstance(row["value"], str) and row["value"].strip():
            device[output] = row["value"]
            device["sourceRefs"].append(
                {key: row[key] for key in ("sourceKey", "sourceVersion", "fieldPath")}
            )
    if device["modelCode"] and device["serialNumber"]:
        device["status"] = "AVAILABLE"
    refund = {"status": "UNAVAILABLE", "requestedAt": None, "sourceRefs": []}
    timing = facts.get("refund.requestedAt")
    if timing and timing["value"] is not None:
        try:
            parsed = datetime.fromisoformat(timing["value"].replace("Z", "+00:00"))
            if parsed.tzinfo is None or "REFUND_TIMING" not in timing["allowedUsages"]:
                raise ValueError("缺少时区或用途")
        except (TypeError, ValueError, AttributeError) as error:
            raise AppError(
                "MATERIAL_REFERENCE_INVALID", "系统退款申请时间格式或用途不符", 502
            ) from error
        refund = {
            "status": "AVAILABLE",
            "requestedAt": timing["value"],
            "sourceRefs": [
                {key: timing[key] for key in ("sourceKey", "sourceVersion", "fieldPath")}
            ],
        }
    return {"device": device, "refund": refund}


async def authorize_materials(state: dict, runtime: dict, *, command: dict | None = None) -> dict:
    """参数: 当前案件事实及本人请求资源。返回: Java签发并核对身份、案件和固定清单的材料授权。"""
    # 1、版本来自刚才查过的Java概况。不能让页面把旧版本或自行填写的版本当成当前依据。
    version = next(
        (row["value"] for row in state["evidence"] if row["fieldPath"] == "case.caseVersion"), None
    )
    if type(version) is not int or version < 0:
        raise AppError("MATERIAL_REFERENCE_INVALID", "案件概况缺少当前版本，不能固定材料范围", 502)
    # 2、为本轮材料生成固定子编号；它区分材料范围和业务范围，不表示又启动一个Agent。
    material_run = str(uuid5(UUID(runtime["runId"]), "selected-materials"))
    settings = runtime["settings"]
    headers = {
        "Authorization": runtime["authorization"],
        "X-Company-Id": runtime["identity"]["companyId"],
        "X-Service-Token": settings.ai_service_token.get_secret_value(),
        "X-Trace-Id": runtime["traceId"],
    }
    grant = await post_java(
        runtime["http"],
        settings.business_base_url.rstrip("/")
        + f"/api/business/aftersale-cases/{runtime['caseId']}/agent-authorizations",
        {
            "runId": material_run,
            "commandId": command["commandId"]
            if command
            else str(uuid5(UUID(material_run), "grant-create")),
            "toolProfile": PROFILE,
            "expectedGrantGeneration": command["expectedGrantGeneration"] if command else 0,
            "expectedCaseVersion": command["expectedCaseVersion"] if command else version,
            "materialIds": runtime["materialIds"],
        },
        headers,
        service="BUSINESS",
    )
    # 3、收到成功响应也要核对“谁、在哪家公司、哪件案、什么用途”，防止用错授权回执。
    expected = {
        **runtime["identity"],
        "runId": material_run,
        "caseId": runtime["caseId"],
        "toolProfile": PROFILE,
        "status": "ACTIVE",
        "projectionVersion": PROJECTION,
    }
    if any(str(grant.get(key)) != str(value) for key, value in expected.items()):
        raise AppError("MATERIAL_SCOPE_MISMATCH", "材料授权的本人、案件或用途不匹配", 502)
    # 4、许可必须未过期，清单必须与选择相同；哈希和对象版本将固定后面读到的原件。
    try:
        UUID(grant["grantId"])
        expires = datetime.fromisoformat(grant["expiresAt"].replace("Z", "+00:00"))
        sources = grant["materialScope"]["materials"]
        valid = (
            expires.tzinfo is not None
            and expires > datetime.now(UTC)
            and re.fullmatch(r"[0-9a-f]{64}", grant["basisHash"])
            and grant["materialScope"]["caseVersion"] == version
            and isinstance(sources, list)
            and len(sources) == len(runtime["materialIds"])
            and {str(item["materialId"]) for item in sources} == set(runtime["materialIds"])
        )
        if not valid:
            raise ValueError("授权失效或清单不同")
        # 5、仅识读约定材料与真实媒体类型。超过文件边界就整次拒绝，不把剩余内容当不存在。
        for item in sources:
            if (
                item["materialType"] not in {"NAMEPLATE", "OTHER"}
                or item["mediaType"] not in {"image/png", "image/jpeg", "application/pdf"}
                or type(item["sourceSize"]) is not int
                or not 0 < item["sourceSize"] <= 5 * 1024 * 1024
                or not re.fullmatch(r"[0-9a-f]{64}", item["sourceHash"])
                or not item["objectVersionId"]
                or item["reviewStatus"] not in {"UNREVIEWED", "USABLE", "UNCLEAR", "CONFLICT"}
            ):
                raise ValueError("原件描述不完整")
    except (KeyError, ValueError, TypeError, AttributeError) as error:
        raise AppError(
            "MATERIAL_SCOPE_INVALID", "材料授权缺少可用的固定版本或完整清单", 502
        ) from error
    return grant


async def load_standard_pages(state: dict, runtime: dict) -> dict:
    """参数: 已固定材料授权、Java连接。返回: 每份材料的全部标准页和PNG，累计最多六页。"""
    grant, settings = state["materialGrant"], runtime["settings"]
    result, total = {}, 0
    headers = {
        "X-Company-Id": runtime["identity"]["companyId"],
        "X-Service-Token": settings.ai_service_token.get_secret_value(),
        "X-Trace-Id": runtime["traceId"],
    }
    endpoint = "/internal/business/agent-materials/delegated-standard-pages"
    if not runtime.get("jobStore"):
        headers["Authorization"] = runtime["authorization"]
        endpoint = "/internal/business/agent-materials/standard-pages"
    # 清单是Java核准的版本；模型不能把materialId、pageNo或下载地址塞入工具参数。
    for material in grant["materialScope"]["materials"]:
        material_id, page_no, page_count = str(material["materialId"]), 1, 1
        result[material_id] = []
        while page_no <= page_count:
            receipt = await post_java(
                runtime["http"],
                settings.business_base_url.rstrip("/") + endpoint,
                {
                    "grantId": grant["grantId"],
                    "runId": grant["runId"],
                    "expectedBasisHash": grant["basisHash"],
                    "materialId": material_id,
                    "pageNo": page_no,
                },
                headers,
                service="BUSINESS",
                # Java要下载原件并转换标准页，45秒与页面看页一致；整体仍受240秒预算限制。
                timeout_seconds=runtime.get("debugTimeoutSeconds") or 45.0,
            )
            page, png = validate_standard_page(receipt, material, page_no, grant, runtime)
            if page_no == 1:
                # 第一页同时给出原件完整页数。先累计全案工作量，再决定是否允许视觉调用。
                page_count = receipt["pageCount"]
                total += page_count
                if total > 6:
                    raise AppError(
                        "MATERIAL_PAGE_LIMIT",
                        "本次材料累计超过六页，请缩小范围；尚未调用视觉模型",
                        422,
                    )
            elif receipt["pageCount"] != page_count:
                raise AppError("MATERIAL_PAGE_CHANGED", "同一材料的页数发生变化", 409)
            result[material_id].append((page, png))
            page_no += 1
    return result


def validate_standard_page(receipt: dict, material: dict, page_no: int, grant: dict, runtime: dict):
    """参数: Java页回执、固定原件、目标页号、授权和身份。返回: 不带凭据的页描述及核过摘要的PNG。"""
    # 1、同一个材料编号可能存在不同内容版本；原件摘要、对象版本和人工状态必须同时相同。
    expected = {
        **runtime["identity"],
        "caseId": runtime["caseId"],
        "runId": grant["runId"],
        "grantId": grant["grantId"],
        "basisHash": grant["basisHash"],
        "projectionVersion": PROJECTION,
        "rendererVersion": RENDERER,
        "pageNo": page_no,
    }
    expected.update(
        {
            key: material[key]
            for key in (
                "materialId",
                "materialType",
                "objectVersionId",
                "sourceHash",
                "reviewStatus",
            )
        }
    )
    if any(str(receipt.get(key)) != str(value) for key, value in expected.items()):
        raise AppError("MATERIAL_PAGE_MISMATCH", "标准页不属于本次授权、固定原件或目标页号", 502)
    # 2、页描述和实际PNG都要核对。仅有合法JSON或一串Base64不能证明它是本案的那一页。
    try:
        if (
            type(receipt["pageCount"]) is not int
            or not page_no <= receipt["pageCount"] <= 5
            or any(type(receipt[key]) is not int or receipt[key] < 1 for key in ("width", "height"))
            or receipt["width"] * receipt["height"] > 8_000_000
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["pageHash"])
            or not isinstance(receipt["imageBase64"], str)
            or len(receipt["imageBase64"]) > 16 * 1024 * 1024
        ):
            raise ValueError("页描述不完整或过大")
        png = base64.b64decode(receipt["imageBase64"], validate=True)
        if (
            not png.startswith(b"\x89PNG\r\n\x1a\n")
            or hashlib.sha256(png).hexdigest() != receipt["pageHash"]
        ):
            raise ValueError("不是预定标准页PNG")
        # PNG头部携带宽高，直接与回执核对；无需另一次缩放造成模型和页面看到不同图。
        if (
            len(png) < 24
            or int.from_bytes(png[16:20], "big") != receipt["width"]
            or int.from_bytes(png[20:24], "big") != receipt["height"]
        ):
            raise ValueError("标准页宽高不一致")
    except (KeyError, ValueError, TypeError) as error:
        raise AppError(
            "MATERIAL_PAGE_INVALID", "标准页格式、页数、尺寸或内容摘要不符合约定", 502
        ) from error
    page_id = str(
        uuid5(
            NAMESPACE_URL,
            f"{material['materialId']}:{material['sourceHash']}:{page_no}:{receipt['pageHash']}",
        )
    )
    return {
        "materialId": str(material["materialId"]),
        "sourceHash": material["sourceHash"],
        "pageId": page_id,
        **{
            key: receipt[key]
            for key in ("pageNo", "pageCount", "pageHash", "width", "height", "rendererVersion")
        },
    }, png


async def recheck_materials(state: dict, runtime: dict):
    """参数: 本次材料授权和当前身份。返回: 无；继续使用或发布前，复核固定材料依据仍有效。"""
    grant, settings = state["materialGrant"], runtime["settings"]
    receipt = await post_java(
        runtime["http"],
        settings.business_base_url.rstrip("/") + "/internal/business/agent-runs/validate-basis",
        {
            "grantId": grant["grantId"],
            "runId": grant["runId"],
            "expectedBasisHash": grant["basisHash"],
        },
        {
            "X-Service-Token": settings.ai_service_token.get_secret_value(),
            "X-Trace-Id": runtime["traceId"],
        },
        service="BUSINESS",
    )
    if (
        receipt.get("basisHash") != grant["basisHash"]
        or receipt.get("projectionVersion") != PROJECTION
    ):
        raise AppError("MATERIAL_BASIS_CHANGED", "材料依据已变化，请重新调查，不沿用本轮候选", 409)


def material_tool_receipt(result: dict) -> dict:
    """参数: 程序已生成的材料核对。返回: 给聊天模型的最小结果，不携带图片、账户或内部凭据。"""
    return {
        "receiptKind": "MATERIAL_CANDIDATES_NOT_BUSINESS_FACTS",
        "notice": result["notice"],
        "items": [
            {
                "materialType": item["materialType"],
                "comparisons": [
                    {"field": row["field"], "status": row["status"], "reason": row["reason"]}
                    for row in item["comparisons"]
                ],
            }
            for item in result["items"]
        ],
    }


def material_response(state: dict, runtime: dict):
    """参数: 本轮图状态及是否预选材料。返回: 已识读结果、明确未使用状态或未选择时的None。"""
    if not runtime.get("materialIds"):
        return None
    if state.get("materialResult"):
        return state["materialResult"]
    return {
        "status": "NOT_USED",
        "items": [],
        "visionModelName": runtime["settings"].vision_model,
        "visionCalls": 0,
        "visionReplayCalls": 0,
        "notice": "本轮没有调用材料工具；没有材料核对结论。",
    }
