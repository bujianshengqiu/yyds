"""材料调查的四步主线：固定全部页面 → 逐页视觉抄录 → 确定性比较 → 核依据发布。"""

import asyncio
import hashlib
from typing import TypedDict
from uuid import NAMESPACE_URL, uuid5

from langgraph.graph import END, START, StateGraph
from langgraph.runtime import Runtime

from app.errors import AppError
from app.materials import service as material_service
from app.materials import store as material_store
from app.materials.files import MAX_PAGES, render_material
from app.materials.model import read_candidates
from app.materials.rules import compare_fields


class MaterialWork(TypedDict, total=False):
    """可加密存档的工作纸；只留固定来源和候选，不把连接、凭据或页图 Base64 放进检查点。"""

    basis: str
    material_basis: str
    reference_basis: str
    expected: dict
    pages: list[dict]
    page_index: int
    candidates: list[dict]
    comparisons: list[dict]


async def investigate_material(state, run, *, checkpointer=None):
    """参数: Worker 资源、已领取原任务、原生检查点。返回: 无，核验通过后在原任务发布报告。"""
    graph = StateGraph(MaterialWork, context_schema=dict)
    graph.add_node("prepare_pages", prepare_pages)
    graph.add_node("extract_page", extract_page)
    graph.add_node("compare_fields", compare)
    graph.add_node("validate_and_publish", publish)
    graph.add_edge(START, "prepare_pages")
    graph.add_edge("prepare_pages", "extract_page")
    graph.add_conditional_edges("extract_page", next_step, ["extract_page", "compare_fields"])
    graph.add_edge("compare_fields", "validate_and_publish")
    graph.add_edge("validate_and_publish", END)
    flow = graph.compile(checkpointer=checkpointer)
    config = {"configurable": {"thread_id": str(run["run_id"])}, "recursion_limit": 16}
    initial = {}
    if checkpointer is not None:
        saved = await flow.aget_state(config)
        if saved.values:
            if not saved.next:
                raise AppError("CHECKPOINT_ALREADY_ENDED", "材料调查已结束，请查看原任务报告", 409)
            # 恢复不重新选材料或交付对象；先复核原双授权及原材料、事实摘要。
            await material_service.validate_execution(state, run)
            initial = None
    await flow.ainvoke(
        initial,
        config=config,
        context={"services": state, "run": run},
        durability="sync" if checkpointer is not None else None,
    )


async def prepare_pages(work: MaterialWork, runtime: Runtime[dict]):
    """参数: 工作纸及本次资源。返回: 固定双域依据、全部页元数据和从零开始的提取位置。"""
    services, run = runtime.context["services"], runtime.context["run"]
    # 1. 独立 CASE_BRIEF 授权取得真实交付；材料授权不能替代交付读取权。
    binding = await material_service.read_reference(services, run)
    await material_service.validate_execution(services, run)
    sources = binding["materialScope"]["materials"]
    if not 1 <= len(sources) <= 3 or len({item["materialId"] for item in sources}) != len(sources):
        raise AppError("MATERIAL_COUNT_INVALID", "本次只处理一至三份不同的固定材料", 422)
    # 2. 已完整保存的页面可直接恢复；未保存时下载原件并全部转换，转换工作不阻塞续租。
    pages = await material_store.load_pages(services.store, run)
    if not pages:
        for source in sources:
            raw = await material_service.read_source(services, run, source)
            pages.extend(await asyncio.to_thread(render_material, raw, source))
        validate_page_set(pages, sources)
        await material_service.validate_execution(services, run)
        await material_store.save_pages(services.store, run, pages)
    else:
        validate_page_set(pages, sources)
    # 3. 所有材料和页面均完成才进入模型。检查点只留位置，PNG 由同任务的加密页存储取回。
    return {
        "basis": binding["compositeBasisHash"],
        "material_basis": binding["materialBasisHash"],
        "reference_basis": binding["referenceBasisHash"],
        "expected": binding["trustedExpected"],
        "pages": [{key: value for key, value in page.items() if key != "png"} for page in pages],
        "page_index": 0,
        "candidates": [],
    }


def validate_page_set(pages, sources):
    """参数: 实际页图列表和固定原件清单。返回: 无；缺页、多页、来源不符或页图变化均停止。"""
    if not 1 <= len(pages) <= MAX_PAGES:
        raise AppError("MATERIAL_PAGE_LIMIT", "全部材料合计必须为一至六页，不能截断", 422)
    descriptors = {source["materialId"]: source for source in sources}
    seen = set()
    for page in pages:
        source = descriptors.get(page.get("materialId"))
        if source is None or page.get("sourceHash") != source["sourceHash"]:
            raise AppError("PAGE_SOURCE_MISMATCH", "页面不属于本次固定原件", 409)
        if not isinstance(page.get("png"), bytes) or hashlib.sha256(
            page["png"]
        ).hexdigest() != page.get("pageHash"):
            raise AppError("PAGE_CHANGED", "保存的页图与摘要不同", 409)
        if any(
            type(page.get(key)) is not int or page[key] <= 0
            for key in ("pageNo", "width", "height")
        ):
            raise AppError("PAGE_INVALID", "页面缺少有效页码或尺寸", 409)
        identity = f"{page['materialId']}:{page['sourceHash']}:{page['pageNo']}:{page['pageHash']}"
        if page.get("pageId") != str(uuid5(NAMESPACE_URL, identity)) or page["pageId"] in seen:
            raise AppError("PAGE_INVALID", "页面标识与来源不符或重复", 409)
        seen.add(page["pageId"])
    for source in sources:
        numbers = [page["pageNo"] for page in pages if page["materialId"] == source["materialId"]]
        if not numbers or numbers != list(range(1, len(numbers) + 1)):
            raise AppError("PAGE_INCOMPLETE", "每份原件必须保留从第一页开始的连续页序", 409)


async def extract_page(work: MaterialWork, runtime: Runtime[dict]):
    """参数: 已固定页面的工作纸及资源。返回: 当前页全部候选，随后进入下一页或比较节点。"""
    services, run = runtime.context["services"], runtime.context["run"]
    # 1. 每页外发前复核原依据；图上的页位置必须和库内这张实际送模页图一致。
    await material_service.validate_execution(services, run)
    pages = await material_store.load_pages(services.store, run)
    fixed = work["pages"][work["page_index"]]
    matching = [page for page in pages if page["pageId"] == fixed["pageId"]]
    if (
        len(matching) != 1
        or {key: value for key, value in matching[0].items() if key != "png"} != fixed
    ):
        raise AppError("PAGE_CHANGED", "待识别页与固定页面清单不同", 409)
    # 2. 只传页图和组合摘要，不传 expected、问题或交付 SN；模型不能照抄标准答案。
    candidates = await read_candidates(services, run, matching[0], work["basis"])
    await material_service.validate_execution(services, run)
    return {"candidates": [*work["candidates"], *candidates], "page_index": work["page_index"] + 1}


def next_step(work: MaterialWork):
    """参数: 刚完成一页的工作纸。返回: 继续提取或开始全页比较的节点名。"""
    return "extract_page" if work["page_index"] < len(work["pages"]) else "compare_fields"


def compare(work: MaterialWork):
    """参数: 所有页的候选和固定交付。返回: 普通规则得出的两字段比较，不让模型决定匹配。"""
    if work["page_index"] != len(work["pages"]):
        raise AppError("PAGE_INCOMPLETE", "全部页面完成前不能形成材料核对结论", 409)
    return {"comparisons": compare_fields(work["candidates"], work["expected"])}


async def publish(work: MaterialWork, runtime: Runtime[dict]):
    """参数: 全页比较结果与当前执行身份。返回: 空更新；核对原依据后向原任务发布候选报告。"""
    services, run = runtime.context["services"], runtime.context["run"]
    observed = await material_service.validate_execution(services, run)
    if work["page_index"] != len(work["pages"]):
        raise AppError("PAGE_INCOMPLETE", "页面尚未处理齐全，不能发布", 409)
    report = {
        "runId": str(run["run_id"]),
        "caseId": str(run["case_id"]),
        "source": "JAVA",
        "basisHash": work["basis"],
        "materialBasisHash": work["material_basis"],
        "referenceBasisHash": work["reference_basis"],
        "observedAt": observed.isoformat(),
        "pages": work["pages"],
        "candidates": work["candidates"],
        "requiresHuman": True,
        "processedPageCount": work["page_index"],
        "modelSource": run["model_config"]["provider"].upper(),
        "report": {
            "comparisons": work["comparisons"],
            "notice": "这是模型候选核对报告，不等于人工复核通过，也不决定质量结论、退款或处理方案。",
        },
    }
    await services.store.publish(run, report, observed)
    return {}
