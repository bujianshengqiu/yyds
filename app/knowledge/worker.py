"""知识构建后台进程。启动 python -m app.knowledge.worker，从 process_build 读一版指引的处理顺序。"""

import argparse
import asyncio
import logging
import signal
from uuid import uuid4

import httpx
import psycopg

from app.errors import AppError
from app.knowledge import build_queue
from app.knowledge.build_service import BuildService, binding
from app.knowledge.parser import parse_document
from app.knowledge.runtime import KnowledgeWorkerSettings, knowledge_resources
from app.knowledge.settings import env_file
from app.persistence.store import Store

log = logging.getLogger("ai16.knowledge")


# 阅读入口是 process_build：先看六步，再进入当前步骤；后台循环和心跳在文件下半部分。
# service 是 runtime.knowledge_resources 创建的 BuildService，只有两个已有的资源：
# service.store 负责 PostgreSQL；service.io 是 KnowledgeIO，负责 Java、MinIO、模型和 Milvus。
async def process_build(
    service: BuildService, task: dict, stop: asyncio.Event | None = None
) -> None:
    """把一份指引依次加工成可供主管审核的知识索引。

    参数: service 是启动时创建的服务；task 是 claim 从 knowledge_build 领取的一行任务，
    含 build_id、原件信息和本轮执行凭据；stop 是进程的停止信号。
    返回: 无。完成后数据库状态为 READY，表示加工完成；内容发布仍需 Java 端审核。
    """
    # 1、读取获准加工的资料：向 Java 取得这次构建对应的原件信息和短时下载地址。
    # 向Java发送请求 确认要构建的资源的有效性
    source = await check_document_source(service, task)
    index_profile = source["indexProfile"]
    log.info("构建步骤1/6 取得获准资料 buildId=%s profile=%s", task["build_id"], index_profile)

    # 2、检查 Milvus 能否接收这批数据：字段、维度、BM25 分词规则、索引和加载状态须匹配。
    # 先查配置再调用付费模型，避免向量算完才发现集合不能使用。
    # 验证Milvus的客户端是否连接成功 对应的集合是否已经创建好了 也就是待会要操作 Milvus 先检查相对应的环境
    await service.io.check_collection_ready(index_profile)
    log.info("构建步骤2/6 Milvus集合已核对 buildId=%s", task["build_id"])

    # 3、下载 → LangChain 切分 → PostgreSQL 保存全文与片段。已完整保存的文档直接复用。
    # 根据Java传递过来的资源路径进行下载原始资源
    # 对原始资源进行切分: 1. 手动切分(层级标题 段落) 2. LangChain 框架切分(递归句子切分 指定切分的长度)
    # 对切分后的片段进行整理 添加位置信息(起始行 终止行 起始的位置 终止的位置) 片段的序号
    # 把整理好的片段内容 存储到 PostgreSQL 中的 knowledge_chunk 表中
    await prepare_document_chunks(service, task, source)
    log.info("构建步骤3/6 原文和片段已就绪 buildId=%s", task["build_id"])

    # 4、分批为尚未生成向量的片段调用 Embedding，并将每批确认结果保存到 PostgreSQL。
    # 正常情况下 都没有生成向量化的值 还有一些不正常的情况(异常中断的)
    # 我们在进行方法跳转的时候 要注意同名的方法有多个实现的情况 IDE 可能会跳转到错误的实现
    # 我们最好是在断点的状态下 看当前的执行是哪个py文件中的方法 然后再进行选择性的跳转
    # 向量化可以使用 OpenAI 也可以使用 HTTP请求的方式 要看你使用的向量化的模型
    # 拿到向量化的值后需要更新到 PostgreSQL 里面
    await generate_vectors_for_pending_chunks(service, task, index_profile, stop)
    log.info("构建步骤4/6 片段语义向量已就绪 buildId=%s", task["build_id"])

    # 5、读取确认结果 → LangChain 写入 Milvus → 完整回读；正文同时用于 Milvus 生成 BM25 索引。
    # 把 PostgreSQL 里面的这些片段都保存到 Milvus 中
    # 我们需要把这些片段都进行 BM25 稀疏索引的计算 然后再添加到  Milvus 中
    manifest_hash = await write_and_verify_milvus(service, task, index_profile)
    log.info("构建步骤5/6 双路索引已写入并核对 buildId=%s", task["build_id"])

    # 6、再确认资料未被撤回，保存 READY 和片段清单摘要。下一轮只向 Java 回传这个完成结果。
    await check_document_source(service, task)
    await build_queue.finish_build(service.store, task, manifest=manifest_hash)
    log.info("构建步骤6/6 技术构建完成，等待回传Java buildId=%s", task["build_id"])


async def check_document_source(service: BuildService, task: dict) -> dict:
    """向 Java 确认当前仍允许加工同一份原件。

    参数: service 提供 Java 客户端；task 保存领取时的固定资料信息及 task_hash。
    返回: Java 核准的来源字典，包含 indexProfile、readUrl、sourceHash 等字段。
    """
    # binding 是 build_service.py 的函数，只提取构建号、文档号、版本号、原件摘要和索引配置。
    # source 是 clients.py 的真实 HTTP 方法；Java 从业务记录查来源，不能由 Worker 任意换文件。
    document_reference = binding(task["source"])
    source = await service.io.source(document_reference)
    # taskHash 是固定输入的摘要。相同 buildId 中途换原件或切分规则，必须停止，不能混用两版结果。
    if source["taskHash"] != task["task_hash"]:
        raise AppError("BUILD_TASK_HASH_MISMATCH", "处理中发现该原件或索引规则已改变", 409)
    return source


async def prepare_document_chunks(service: BuildService, task: dict, source: dict) -> None:
    """下载和切分原件，把一份完整结果保存到 PostgreSQL。

    参数: service 提供下载和数据库连接；task 为当前任务；source 为 Java 核准的固定原件。
    返回: 无。正常完成后，全文及全部片段在一个事务中保存，恢复执行时可直接复用。
    """
    # normalized_hash 是标准化全文的 SHA256，不是“向量是否存在”的标记。
    # save_chunks 只有在全文和所有片段一起提交时才写入它，因此有值就说明切分结果已完整保存。
    chunks_already_saved = bool(task["normalized_hash"])
    if chunks_already_saved:
        log.info("复用已保存的全文和片段，不重复下载切分 buildId=%s", task["build_id"])
        return

    # download 的方法体直接展示 HTTP GET、流式收取字节和版本/长度/摘要检查。
    # 连接到MinIO中进行原始文档的下载
    file_bytes = await service.io.download(source)
    # parse_document 在 parser.py 中依次识别章节、循环切分长段、记录原文位置。
    # asyncio.to_thread 来自 Python 标准库：把同步解析放到线程中，避免阻塞本进程的心跳。
    # 输入是文件字节和资料信息；输出是标准化全文字符串与片段字典列表，并非生成向量。
    full_text, chunks = await asyncio.to_thread(parse_document, file_bytes, source)

    # 下载和解析期间可能撤回资料，落库前再核对；数据库写入还会检查本轮领取资格。
    await check_document_source(service, task)
    # save_chunks 中可直接看到 INSERT knowledge_chunk 和 UPDATE knowledge_build 的 SQL。
    await build_queue.save_chunks(service.store, task, full_text, chunks)
    log.info("已保存完整切分结果 buildId=%s chunks=%s", task["build_id"], len(chunks))


async def generate_vectors_for_pending_chunks(
    service: BuildService, task: dict, index_profile: str, stop: asyncio.Event | None = None
) -> None:
    """分批生成尚未确认的语义向量，已保存的向量直接复用。

    参数: service 提供数据库与 Embedding 客户端；task 为当前任务；index_profile 指定
    固定模型及维度；stop 通知本函数不要再发送下一批请求。
    返回: 无。每批成功后保存向量和实际用量；没有待处理片段时结束。
    """
    # repair_pending 表示“只修复 Milvus 索引”：原文和向量已确认，直接进入下一步重新写索引。
    # 这与首次导入不同，不应再发送模型请求，也不应产生新的 Embedding 费用。
    if task["repair_pending"]:
        log.info("本次仅修复索引，复用PostgreSQL确认向量 buildId=%s", task["build_id"])
        return

    while True:
        # 每一批开始前检查停机信号；已经发出的上一批会先保存，不在模型回执到达前强行退出。
        if stop is not None and stop.is_set():
            raise AppError("WORKER_STOPPING", "已保存到上一批，请由后续领取继续", 503)
        # 发送请求给 Java 业务系统进行验证
        await check_document_source(service, task)

        # next_embedding 直接用 SQL 取当前 buildId 下 vector_ciphertext IS NULL 的片段。
        # 首次导入时全部符合；中断恢复时只有尚未保存确认向量的片段符合，不是在修复“丢失向量”。
        # 同一个短事务还会检查预算、登记本批调用，返回：调用编号、片段编号列表、模型输入列表。
        batch = await build_queue.next_embedding(service.store, task)
        if batch is None:
            return
        attempt_id, chunk_ids, input_texts = batch
        log.info("生成待处理片段的语义向量 buildId=%s chunks=%s", task["build_id"], len(chunk_ids))
        try:
            # embed 在 vectors.py 中调用真实 Embedding HTTP 接口，返回 vectors、摘要和 inputTokens。
            # 这里计算语义向量；BM25 稀疏向量稍后由 Milvus 根据原样正文生成。
            embedding_result = await service.io.embed(index_profile, input_texts)
        except AppError as error:
            # 请求失败也可能产生费用。登记回执状态与已知用量，再停止本次处理，不能假装免费成功。
            await build_queue.finish_embedding(service.store, task, attempt_id, error=error)
            raise
        try:
            # 模型计算期间若资料被撤回，仅登记已经产生的费用，不将这批向量作为可用结果。
            await check_document_source(service, task)
        except AppError:
            await build_queue.finish_embedding(
                service.store, task, attempt_id, result=embedding_result, usage_only=True
            )
            raise
        # 只有整批向量通过核验、当前执行资格仍有效，才一起落库；下一轮 SQL 就不会再选中它们。
        await build_queue.finish_embedding(service.store, task, attempt_id, result=embedding_result)


async def write_and_verify_milvus(service: BuildService, task: dict, index_profile: str) -> str:
    """把 PostgreSQL 已确认的片段与向量写入 Milvus，并逐条读回核对。

    参数: service 提供两种存储连接；task 为当前构建；index_profile 指定目标集合和索引规则。
    返回: 本次完整片段清单的摘要，只有写入并核对成功，主线才可登记 READY。
    """
    await check_document_source(service, task)
    # index_records 读取当前构建的所有片段，解密已保存正文/向量，核验摘要后组装成索引记录。
    # 刚刚我们已经把所有的片段 和 片段对应的向量化的值 都存储到了 PostgreSQL 中
    # 我们还需要再次进行向量化 和 切分吗 ?? 不需要了 直接从个  PostgreSQL 中取出来 直接存储到 Milvus 中就可以了
    # 查询的时候根据 build_id 进行查询所有的片段
    records, manifest_hash = await build_queue.index_records(service.store, task)
    # upsert 在 vectors.py 中直接调用 LangChain 写入。相同 chunk_id 重试仍对应同一片段。
    # 它使用本批已确认向量，不再请求模型；Milvus 对 text 分词并生成 sparse 字段，用于 BM25。
    # 把查询到的片段数据 新增到  Milvus 同时使用 BM25 进行词条的稀疏向量的计算
    await service.io.upsert(index_profile, records)
    # verify 按完整 chunk_id 清单回读并核对原文、归属和向量，不能只看到写入回执就认定完成。
    # 整个片段都插入到 Milvus 之后 还需要跟 PostgreSQL 做一次核对
    await service.io.verify(index_profile, records)
    return manifest_hash


async def send_report(service: BuildService, lease: dict) -> None:
    """参数: 终态任务。返回: 无，将同一份成功或失败结果回报 Java，超时只重试回传。"""
    ready = lease["status"] == "READY"
    payload = {
        **binding(lease["source"]),
        "status": lease["status"],
        "errorCode": lease["error_code"],
        "chunkCount": lease["chunk_count"] if ready else 0,
        "normalizedHash": lease["normalized_hash"] if ready else None,
        "chunkManifestHash": lease["manifest_hash"] if ready else None,
    }
    try:
        await service.io.report(payload)
        outcome = "ACKED"
    except AppError as error:
        # Java 已撤回或拒绝此固定结果时停止回传；通信超时无法证明结果，过一会用同一 buildId 再确认。
        rejected = {
            "BUILD_CANCELLED",
            "BUILD_NOT_FOUND",
            "DOCUMENT_DISABLED",
            "BUILD_BINDING_CONFLICT",
            "BUILD_REPORT_CONFLICT",
            "BUILD_STATE_CONFLICT",
            "BUILD_REPORT_INVALID",
        }
        outcome = "REJECTED" if error.code in rejected else "PENDING"
    await build_queue.finish_report(service.store, lease, outcome)


async def keep_lease(store: Store, lease: dict) -> None:
    """参数: 当前构建及领取凭据。返回: 无，每十秒在数据库确认本次执行仍持有资格。"""
    while True:
        await asyncio.sleep(10)
        await build_queue.heartbeat(store, lease)

# 知识 Worker 执行任务的业务实现
# 任务的领取 和 任务的执行
async def run_once(service: BuildService, owner: str, stop: asyncio.Event | None = None) -> bool:
    """参数: 构建服务、进程编号。返回: 本轮是否领到任务，测试和后台循环使用同一个入口。"""
    # 任务的领取 claim
    build_task = await build_queue.claim(service.store, owner)
    if build_task is None:
        return False
    # READY/FAILED/CANCELLED 的构建只回报结果；其余状态进入六步加工主线。
    reporting = build_task["status"] in {"READY", "FAILED", "CANCELLED"}
    log.info("领取知识任务 buildId=%s status=%s", build_task["build_id"], build_task["status"])
    # asyncio.create_task 启动两个可并发等待的协程：加工/回传与续租。它不等于数据库中的任务行。
    processing_task = asyncio.create_task(
        send_report(service, build_task) if reporting else process_build(service, build_task, stop)
    )
    heartbeat_task = asyncio.create_task(keep_lease(service.store, build_task))
    try:
        # 调用模型时仍要续租；任一项失败就停止这一轮，所有数据库写入也会再次核对代次。
        done, _ = await asyncio.wait(
            (processing_task, heartbeat_task), return_when=asyncio.FIRST_COMPLETED
        )
        if heartbeat_task in done:
            await heartbeat_task
        await processing_task
    except AppError as error:
        if error.code != "LEASE_LOST" and not reporting:
            try:
                if error.code == "WORKER_STOPPING":
                    await build_queue.release(service.store, build_task)
                else:
                    await build_queue.finish_build(service.store, build_task, error=error)
            except AppError as stopped:
                if stopped.code != "LEASE_LOST":
                    raise
        log.warning("知识任务中断 buildId=%s code=%s", build_task["build_id"], error.code)
    finally:
        processing_task.cancel()
        heartbeat_task.cancel()
        # 把Worker进程和心跳的进程都执行结束
        await asyncio.gather(processing_task, heartbeat_task, return_exceptions=True)
    return True


async def main(once: bool = False) -> None:
    """参数: 是否只执行一轮。返回: 无，按需独立运行知识 Worker，关闭时释放客户端。"""
    owner = f"knowledge-{uuid4()}"
    stop = asyncio.Event()
    # 停机时允许正在付费的一批先写回结果，然后停止领取。强制断电时，租约与调用账本负责恢复。
    loop = asyncio.get_running_loop()

    def on_signal(_signum, _frame):
        """参数: 系统停机信号与栈帧。返回: 无，通知主循环在安全的批次边界退出。"""
        loop.call_soon_threadsafe(stop.set)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, on_signal)
    # 1. 只加载Java连接和知识资源；知识Worker不创建聊天模型，也不启动案件任务运行器。
    settings = KnowledgeWorkerSettings(_env_file=env_file())
    timeout = httpx.Timeout(
        settings.http_read_timeout_seconds, connect=settings.http_connect_timeout_seconds
    )
    async with (
        httpx.AsyncClient(timeout=timeout, follow_redirects=False, trust_env=False) as http,
        knowledge_resources(settings, http) as state,
    ):
        # 资源字典包含不同对象；在取出位置明确类型，让 IDE 从 main 起沿真实服务跳转。
        builds: BuildService | None = state["builds"]
        if builds is None:
            raise AppError("KNOWLEDGE_DISABLED", "请先开启知识构建", 503)
        # 2. 实际领取条件仍在run_once→build_queue.claim中；这里仅负责循环和空闲等待。
        while not stop.is_set():
            try:
                # 真正处理任务的业务实现逻辑
                busy = await run_once(builds, owner, stop)
            except psycopg.Error:
                if once:
                    raise
                log.warning("知识队列暂时无法访问，稍后重新连接")
                busy = False
            if once:
                return
            if not busy:
                try:
                    await asyncio.wait_for(stop.wait(), timeout=settings.worker_poll_seconds)
                except TimeoutError:
                    continue


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description="知识构建 Worker")
    parser.add_argument("--once", action="store_true", help="领取并处理一项工作后退出")
    asyncio.run(main(parser.parse_args().once))
