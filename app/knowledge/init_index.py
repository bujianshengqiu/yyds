"""部署时准备固定Milvus集合；已存在的集合只核对，不覆盖已有资料。"""

import argparse

from app.knowledge.runtime import KnowledgeWorkerSettings
from app.knowledge.settings import KnowledgeSettings, env_file, index_config
from app.knowledge.vectors import (
    HYBRID_PROFILE,
    INDEX,
    SPARSE_INDEX,
    KnowledgeVectors,
    index_fields,
    load_sdk,
)


def initialize(config, profile):
    """参数: 知识连接配置和固定索引名。返回: 无，创建缺失集合并核对实际结构与加载状态。

    MilvusClient.create_schema、prepare_index_params来自PyMilvus，分别描述字段和索引。
    这是部署动作；正常Worker只使用核对后的集合，不在请求失败时悄悄重建或删除资料。
    """
    ctor, types, _, _ = load_sdk()
    from pymilvus import Function, FunctionType

    profile_config = index_config(profile)
    name = profile_config["collection"]
    connection = ctor(
        uri=config.milvus_uri, token=config.milvus_token.get_secret_value(), timeout=5
    )
    try:
        # 1、集合不存在才创建。新混合配置使用新名称，历史集合和引用保留。
        if not connection.has_collection(name, timeout=5):
            schema = ctor.create_schema(auto_id=False, enable_dynamic_field=False)
            for field, (kind, size) in index_fields(types, profile).items():
                options = {"is_primary": True} if field == "chunk_id" else {}
                if kind == types.VARCHAR:
                    options["max_length"] = size
                if kind == types.FLOAT_VECTOR:
                    options["dim"] = size
                if field == "text":
                    options["enable_analyzer"] = True
                    options["analyzer_params"] = profile_config["analyzer"]
                schema.add_field(field, kind, **options)

            # 2、声明text→sparse的BM25内置函数；服务端分词，不调用另一个大模型。
            if profile == HYBRID_PROFILE:
                schema.add_function(
                    Function(
                        name=profile_config["bm25Function"],
                        function_type=FunctionType.BM25,
                        input_field_names=["text"],
                        output_field_names=["sparse"],
                    )
                )

            # 3、稠密向量和关键词各有一个索引；查询时在同一个范围内分别取候选。
            indexes = ctor.prepare_index_params()
            indexes.add_index(
                field_name="embedding",
                index_name=INDEX,
                index_type="HNSW",
                metric_type="COSINE",
                params={"M": 16, "efConstruction": 128},
            )
            if profile == HYBRID_PROFILE:
                indexes.add_index(
                    field_name="sparse",
                    index_name=SPARSE_INDEX,
                    index_type=profile_config["sparseIndexType"],
                    metric_type=profile_config["sparseMetric"],
                    params={
                        "inverted_index_algo": profile_config["sparseAlgorithm"],
                        "bm25_k1": profile_config["bm25K1"],
                        "bm25_b": profile_config["bm25B"],
                    },
                )
            connection.create_collection(
                name,
                schema=schema,
                index_params=indexes,
                consistency_level="Strong",
                timeout=30,
            )

        # 4、把集合加载到可查询状态，再读实际字段、分析器和两路索引，不能只信创建返回成功。
        connection.load_collection(name, timeout=30)
        manager = KnowledgeVectors(config, None)
        manager.client = connection
        manager._checked_client(profile)
    finally:
        connection.close()


def main():
    """参数: 命令行--profile。返回: 无，只输出已核对集合名，不输出连接密钥。"""
    parser = argparse.ArgumentParser(description="初始化并核对案件知识索引")
    parser.add_argument(
        "--profile",
        choices=("KB_BAILIAN_V1", "KB_TEXT_V1", HYBRID_PROFILE),
        default=HYBRID_PROFILE,
    )
    profile = parser.parse_args().profile
    config = KnowledgeSettings(_env_file=env_file())
    base = KnowledgeWorkerSettings(_env_file=env_file())
    config.check(base.ai_service_token.get_secret_value())
    initialize(config, profile)
    print(f"已核对知识集合 {index_config(profile)['collection']}")


if __name__ == "__main__":
    main()
