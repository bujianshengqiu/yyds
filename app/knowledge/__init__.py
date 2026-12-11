"""案件知识业务有两条入口。

资料送审后，从 worker.process_build 看一份文件如何下载、切分、存原文、写索引和回传。
客服提问后，从 answer.investigate_knowledge 看如何按权限查版本、取原文、生成带引用的答复。
API 只受理和查询；Java 保管发布与撤回状态，每次展示原文都要核对当前许可。
"""
