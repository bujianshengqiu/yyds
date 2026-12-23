"""API和案件Worker的连接生命周期：仅创建资源，不隐藏业务主线。"""

import hashlib
import logging
from contextlib import asynccontextmanager
from pathlib import Path

import httpx

from app.clients.model_client import ModelSettings, build_fallback_model, build_model
from app.investigation_settings import InvestigationSettings, environment_file
from app.jobs.store import JobStore, fingerprint
from app.knowledge.runtime import KnowledgeDatabaseSettings, knowledge_resources


@asynccontextmanager
async def investigation_resources():
    """参数: 无，从本工程.env读配置。返回: async with期间共用的Java、模型和数据库资源。"""
    # HTTP信息日志可能包含签名下载地址；API与两类调用方共用此处的安全日志边界。
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = InvestigationSettings(_env_file=environment_file())
    model_settings = ModelSettings(_env_file=environment_file())
    # 同一资源函数供API与案件Worker使用，避免两进程的模型、时限或恢复摘要不一致。
    # 仅显式本地调试时放宽网络等待；这不会替本人续权，也不会取消执行代次校验。
    java_timeout_seconds = 10.0
    debug_timeout_seconds = None
    if settings.debug_timeouts_enabled:
        debug_timeout_seconds = settings.debug_timeout_seconds
        java_timeout_seconds = debug_timeout_seconds
        model_settings.timeout_seconds = debug_timeout_seconds
        logging.getLogger("ai16.investigation").warning(
            "本地断点调试已启用：调查及外部调用上限%s秒", debug_timeout_seconds
        )
    # 同一百炼账号可以共用Key；视觉模型独立命名，不能拿文本模型去识读图片。
    vision = None
    if settings.materials_enabled and settings.vision_enabled:
        key = settings.vision_api_key
        if not key.get_secret_value().strip():
            key = model_settings.api_key
        vision_settings = model_settings.model_copy(
            update={
                "name": settings.vision_model,
                "api_key": key,
                "temperature": 0,
                "timeout_seconds": debug_timeout_seconds or settings.vision_timeout_seconds,
            }
        )
        vision = build_model(vision_settings)
    # 只创建连接对象，启动时不收费调用模型；知识功能关闭时也不要求数据库或向量库。
    async with httpx.AsyncClient(
        timeout=java_timeout_seconds, follow_redirects=False, trust_env=False
    ) as http:
        # 知识资源负责正文与向量库；下方单独准备案件任务库，两类Worker职责不同。
        async with knowledge_resources(settings, http) as knowledge:
            # 备用通道：只在配置了 QH_FALLBACK_MODEL_NAME 时创建，默认None不改变现有行为。
            # 创建客户端本身不发请求、不产生费用；主通道正常时它一次也不会被调用。
            fallback_model = build_fallback_model(model_settings, settings)
            resources = {
                **knowledge,
                "settings": settings,
                "http": http,
                "model": build_model(model_settings),
                "modelName": model_settings.name,
                "modelTimeout": model_settings.timeout_seconds,
                "fallbackModel": fallback_model,
                # 只记录模型名用于日志，不记录备用通道密钥或地址。
                "fallbackModelName": getattr(settings, "fallback_model_name", "") or None,
                "visionModel": vision,
                "debugTimeoutSeconds": debug_timeout_seconds,
            }
            jobs = None
            if settings.investigation_jobs_enabled:
                database = KnowledgeDatabaseSettings(_env_file=environment_file())
                jobs = JobStore(
                    database.database_dsn(),
                    database.state_aes_key_base64.get_secret_value(),
                    # 调试器暂停整个进程时心跳也会暂停；显式调试租约要给出相同有限窗口。
                    max(settings.investigation_lease_seconds, debug_timeout_seconds or 0),
                )
                await jobs.ready()
            resources["jobs"] = jobs
            # 摘要固定全局运行配置，不含Key/Token和每笔业务输入；恢复时不接受不同Prompt或模型。
            source_root = Path(__file__).resolve().parent
            files = [
                source_root / "graphs/case_investigation.py",
                source_root / "prompts/case_investigation.py",
                source_root / "materials/investigation_reading.py",
                source_root / "prompts/material_investigation.py",
                source_root / "tools/case_investigation.py",
                source_root / "services/case_investigation_report.py",
                source_root / "knowledge/investigation_search.py",
                source_root / "knowledge/vectors.py",
                source_root / "knowledge/search.py",
                source_root / "knowledge/search_store.py",
                source_root / "knowledge/clients.py",
                source_root / "knowledge/settings.py",
                # 节点消息、材料比较和引用规则改变后，也不能把原检查点当成同一个实现继续运行。
                source_root / "schemas/case_investigation.py",
                source_root / "materials/rules.py",
                source_root / "materials/investigation.py",
                source_root / "knowledge/answer_rules.py",
                source_root / "services/case_investigation.py",
                source_root / "jobs/checkpoints.py",
                source_root / "jobs/worker.py",
                source_root / "jobs/store.py",
                source_root / "jobs/service.py",
                source_root / "clients/model_client.py",
                source_root / "investigation_resources.py",
            ]
            config = {
                key: value
                for key, value in settings.model_dump(mode="json").items()
                if "key" not in key and "token" not in key
            }
            resources["runtimeHash"] = fingerprint(
                {
                    "workflow": "case-investigation-jobs-v1",
                    "config": config,
                    "model": model_settings.snapshot(
                        model_settings.name, model_settings.public_endpoint()
                    ),
                    "temperature": model_settings.temperature,
                    "timeout": model_settings.timeout_seconds,
                    "sources": [hashlib.sha256(path.read_bytes()).hexdigest() for path in files],
                }
            )
            yield resources
