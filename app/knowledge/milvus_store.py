"""适配固定版本的 LangChain-Milvus：只读写部署人员已经核对过的集合。"""

from langchain_milvus import Milvus


class VerifiedCollection(Milvus):
    """LangChain 负责 Document 写入和向量检索，集合结构由部署命令维护。"""

    def _init(self, **kwargs):
        """参数: 框架初始化参数。返回: 无；显式声明查询所需字段，避免框架另行建表或修改索引。"""
        from app.knowledge.vectors import METADATA

        self.fields = list(METADATA)
        if self._text_field == "text":
            self.fields.append("text")
        # 不把sparse作为返回字段；BM25函数输出只供索引查询，最终正文还要回PostgreSQL核对。

    def _handle_batch_operation_exception(self, error, batch, offset, total, operation):
        """参数: 框架写入错误和批次信息。返回: 无，向外抛出错误但不打印原文或完整向量。

        LangChain默认错误日志会附第一条Document。知识正文属于受控资料，只由上层记录稳定错误码。
        """
        raise error

    @property
    def col(self):
        """参数: 无。返回: 已核对的集合名，供检索入口判断集合已存在。"""
        # 框架的默认判断会再用 ORM 别名创建连接，本项目已经用同版本的 SDK 核对集合及加载状态。
        return self.collection_name

    def _parse_documents_from_search_results(self, results):
        """参数: 一个问题向量的 Milvus 命中。返回: 经过主键核实的 LangChain 文档及相似度。"""
        if results is None or len(results) != 1:
            raise ValueError("一个问题向量必须返回一批候选")
        for hit in results[0]:
            entity = hit["entity"]
            ids = [hit[key] for key in ("id", "chunk_id") if key in hit.keys()]
            if not ids or any(value != entity.get("chunk_id") for value in ids):
                raise ValueError("候选主键和片段编号不一致")
        return super()._parse_documents_from_search_results(results)
