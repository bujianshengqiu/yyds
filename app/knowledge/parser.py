"""资料切分主线：核对原件 → 识别章节 → LangChain 循环切分 → 保存每片的原文位置。

从 parse_document 开始阅读。实际调用 LangChain 的位置是本文件的 split_block；
本文件只计算全文和片段，不连接 PostgreSQL、Milvus，也不调用向量模型。
"""

import hashlib
import re
from bisect import bisect_right

from app.errors import AppError
from app.knowledge.settings import digest


def text_hash(value: str) -> str:
    """参数: 原文字段。返回: UTF-8 原文的 SHA256，供回读校验。"""
    return hashlib.sha256(value.encode()).hexdigest()


def embedding_text(source, heading, text):
    """参数: 资料、小节与正文。返回: 含型号和标题的模型输入，区分不同型号的同名章节。"""
    return f"资料：{source['title']}；型号：{source['modelCode']}；小节：{heading}。\n{text}"


def chunk_manifest(rows, source, normalized_hash):
    """参数: 排好序的片段、Java 固定来源及全文摘要。返回: 主管审核及客服引用共用的完整清单摘要。"""
    chunks = []
    for row in rows:
        chunks.append(
            {
                "chunkId": row["chunk_id"],
                "chunkNo": row["chunk_no"],
                "headingPath": row["heading_path"],
                "locator": row["locator"],
                "textHash": row["text_hash"],
                "embeddingInputHash": row["embedding_input_hash"],
                "vectorHash": row["vector_hash"],
            }
        )
    return digest(
        {
            "buildId": source["buildId"],
            "indexConfig": source["indexConfig"],
            "normalizedHash": normalized_hash,
            "chunks": chunks,
        }
    )

# 解析文档 然后进行进行切分
def parse_document(raw: bytes, source: dict) -> tuple[str, list[dict]]:
    """把下载的文件切成可以逐片检索、回到原文核对的资料。

    参数: raw 是 MinIO 下载的文件字节；source 是 Java 核准的标题、型号、版本和摘要。
    返回: (text, chunks)，分别是统一换行后的全文和带原文、位置、编号的片段列表。
    """
    # 1. 确认拿到的就是送审原件，统一换行；全文与引用共用这一份行号、字符位置。
    text, line_starts = read_confirmed_source(raw, source)
    # 2. 先识别正文、标题、表格和代码，防止把另一小节的规则误接到当前小节。
    # 切分做了两步 第一步是手动切分 第二步就是使用框架切分器进行切分
    # 这步切分是实现了 层级标题 段落 表格 代码段等这样的切分
    blocks = document_blocks(text, line_starts, source["mediaType"])
    # 3. 将过长的段落切成有重叠的小块；同一小节相邻的短段落满足长度限制时合并。
    # 将过长的段落再次进行切分
    ranges = collect_chunk_ranges(text, blocks, source)
    # 4. 把原文位置、摘要和稳定编号保存到各个片段；客服点引用时就能回到原文位置。
    # 切分完成后 我们还需要把切分后的片段进行整理
    chunks = make_citable_chunks(text, line_starts, ranges, source)
    return text, chunks


def read_confirmed_source(raw, source):
    """参数: 原件字节和送审版本。返回: 规范化全文及各行首字符的位置，用于后续定位。"""
    # 哈希检查使用未经解码的字节，换行和编码规范化必须放在它后面。
    if source["mediaType"] not in ("text/plain", "text/markdown"):
        raise AppError("DOCUMENT_TYPE_UNSUPPORTED", "只支持文本和 Markdown", 422)
    if len(raw) != source["sourceSize"] or not 0 < len(raw) <= 2097152:
        raise AppError("DOCUMENT_SIZE_INVALID", "原件大小与固定版本不一致", 422)
    if hashlib.sha256(raw).hexdigest() != source["sourceHash"]:
        raise AppError("SOURCE_HASH_MISMATCH", "原件摘要与送审版本不同", 409)
    try:
        text = raw.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as error:
        raise AppError("DOCUMENT_ENCODING_INVALID", "原件必须为 UTF-8 文本", 422) from error
    if not text.strip() or any(ord(ch) < 32 and ch not in "\r\n\t" for ch in text):
        raise AppError("DOCUMENT_CONTENT_INVALID", "文档无有效正文或含控制字符", 422)
    line_starts = [0]
    for newline in re.finditer("\n", text):
        line_starts.append(newline.end())
    return text, line_starts


def collect_chunk_ranges(text, blocks, source):
    """先切开长段落，再把同一小节中相邻的短段落合并。

    参数: text 为全文；blocks 为正文块的起止位置、标题和不可拆标志；source 为资料信息。
    返回: 每片在全文中的 (起点, 终点, 标题路径, 不可拆标志)，终点不包含在片段内。
    """
    import tiktoken

    # tiktoken 是本地计数库。encode_ordinary(文字) 返回 token 编号列表，len 用来计数。
    # 这里采用固定的本地计数规则限制输入长度；实际模型用量以提供方的回执为准。
    encoding = tiktoken.get_encoding("cl100k_base")
    spans = []
    for block_start, block_end, heading, atomic in blocks:
        # 1、切分器处理的是当前正文块，返回的位置从该块的第 0 个字符开始算。
        pieces = split_block(text[block_start:block_end], source, heading, encoding, atomic)
        for local_start, local_end in pieces:
            # 2、加上正文块在全文中的起点，得到最终引用需要的全文位置。
            chunk_start = block_start + local_start
            chunk_end = block_start + local_end

            # 3、短段可合并，但只能是同一小节、相邻且中间只有空白的普通正文。
            # 表格/代码要完整保留；已经重叠的两片也不能再合并，否则会改变切分边界。
            if spans and not atomic:
                previous_start, previous_end, previous_heading, previous_atomic = spans[-1]
                if (
                    not previous_atomic
                    and previous_heading == heading
                    and previous_end <= chunk_start
                    and chunk_end - previous_start <= 500
                ):
                    merged_text = text[previous_start:chunk_end]
                    if (
                        not text[previous_end:chunk_start].strip()
                        and len(
                            encoding.encode_ordinary(embedding_text(source, heading, merged_text))
                        )
                        <= 800
                    ):
                        spans[-1] = (previous_start, chunk_end, heading, False)
                        continue

            # 4、不能合并就保留独立片段；数量上限针对整份文档，超限要明确停止。
            spans.append((chunk_start, chunk_end, heading, atomic))
            if len(spans) > 256:
                raise AppError(
                    "NEEDS_DOCUMENT_REVIEW", "资料超过 256 个片段，请拆成多份资料送审", 422
                )
    if not spans:
        raise AppError("DOCUMENT_CONTENT_INVALID", "文档只有标题或分隔符", 422)
    return spans


def make_citable_chunks(text, line_starts, ranges, source):
    """参数: 全文、行起点、片段范围和资料版本。返回: 带原文、行号、稳定编号和向量输入摘要的片段。"""
    import tiktoken

    encoding = tiktoken.get_encoding("cl100k_base")
    # 同一段话即使出现两次，也要记录各自的位置，而不是按文字内容去重。
    # bisect_right 来自 Python 标准库：在各行起点中定位字符，得到从 1 开始的行号。
    # 右端点不含在正文里，所以用 chunk_end - 1 算片段最后一行。
    chunks = []
    for number, (chunk_start, chunk_end, heading, _) in enumerate(ranges, 1):
        body = text[chunk_start:chunk_end]
        locator = {
            "startLine": bisect_right(line_starts, chunk_start),
            "endLine": bisect_right(line_starts, chunk_end - 1),
            "charStart": chunk_start,
            "charEnd": chunk_end,
        }
        value_hash = text_hash(body)
        # 相同构建、相同切分顺序、相同位置和正文，生成相同 chunkId，重试不会新增另一套编号。
        uid = digest(
            {
                "buildId": source["buildId"],
                "chunkNo": number,
                "locator": locator,
                "textHash": value_hash,
            }
        )
        # 这段文字稍后用于向量化，不是让聊天模型回答问题的 Prompt。
        # 标题和型号参与向量输入；text 字段仍保存原样正文，保证可以回到全文核对。
        prompt = embedding_text(source, heading, body)
        chunks.append(
            {
                "chunk_no": number,
                "chunk_id": uid,
                "text": body,
                "text_hash": value_hash,
                "heading_path": heading,
                "locator": locator,
                "embedding_input_hash": text_hash(prompt),
                "token_count": len(encoding.encode_ordinary(prompt)),
            }
        )
    return chunks


def document_blocks(text, starts, media_type):
    """参数: 规范化全文、行首偏移、资料类型。返回: 正文区间、所在标题、能否继续拆分。"""
    if media_type == "text/plain":
        return [
            (m.start(), m.end(), "正文", False)
            for m in re.finditer(r"\S[^\n]*(?:\n(?![ \t]*\n)[^\n]+)*", text)
        ]
    from markdown_it import MarkdownIt

    # MarkdownIt 来自 markdown-it-py：输入 Markdown 全文，输出标题、段落、表格等结构标记。
    # 它只识别结构，不做向量化，也不是大模型的 token 计数器。
    tokens = MarkdownIt("commonmark").enable("table").parse(text)
    headings, blocks = [], []
    for i, token in enumerate(tokens):
        # 只取最外层块，否则一张表会在表、行、单元格三个层级重复入库。
        if token.level or not token.map:
            continue
        if token.type == "heading_open":
            level = int(token.tag[1:])
            headings = [(n, name) for n, name in headings if n < level]
            headings.append((level, tokens[i + 1].content))
            continue
        if token.type == "hr":
            continue
        # token.map 是这个正文块的起止行（从 0 开始、右端不含）。starts 把行号转成字符位置。
        left, right = token.map
        start = starts[left]
        end = starts[right] if right < len(starts) else len(text)
        end = start + len(text[start:end].rstrip("\n"))
        heading = " / ".join(name for _, name in headings) or "正文"
        if len(heading) > 1000:
            raise AppError("NEEDS_DOCUMENT_REVIEW", "标题层级过长，无法可靠定位", 422)
        if end > start and text[start:end].strip():
            blocks.append(
                (
                    start,
                    end,
                    heading,
                    token.type in {"table_open", "fence", "code_block", "html_block"},
                )
            )
    return blocks


def split_block(body, source, heading, encoding, atomic):
    """使用 LangChain 把一个长正文块循环切完，并保留可以核对的重叠范围。

    参数: body 是当前正文块；source/heading 用于补齐向量输入的资料标题和小节；
    encoding 是本地 token 计数器；atomic 为 True 表示表格、代码等必须保持完整的块。
    返回: 相对于 body 的 (起点, 终点) 列表，终点不包含在片段内。
    """
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    # RecursiveCharacterTextSplitter 切分规则 我们可以指定 chunk_size
    # 然后开始按照 chunk_size 进行切分 但是并不是严格的按照长度进行切割 而是在这个长度的附近找我们指定的分隔符
    # 然后在分隔符的位置进行分割 包装每个片段的完整性 不能把一个句子切分成多个片段
    # 如果在切分的时候遇到了异常 我们应该怎么做 人工处理掉 重新上传 再重新切分

    # 1、表格/代码不按句子拆。超过本项目的 800 token 输入限制时，要求编辑调整原文。
    # 普通正文的 500 字符限制不用于拆表格；这里仍必须检查带标题、型号后的整体 token 数。
    if atomic:
        if len(encoding.encode_ordinary(embedding_text(source, heading, body))) > 800:
            raise AppError("NEEDS_DOCUMENT_REVIEW", "完整表格或代码超过输入上限", 422)
        return [(0, len(body))]

    # 2、从正文开头循环推进，每轮最多取 500 字符，给下一片保留最多 80 字符重叠。
    # start 是当前片段的起点，不是每轮重新从整份文档的第一个字符查找。
    spans = []
    start = 0
    while start < len(body):
        chunk_size = min(500, len(body) - start)
        while chunk_size >= 1:
            chunk_overlap = min(80, chunk_size // 2)
            # 3、RecursiveCharacterTextSplitter 是 LangChain 的递归字符切分器。
            # split_text(文字) 返回有序的字符串列表；依次尝试换行、句号等分隔，最后按字符切。
            # keep_separator 保留分隔符，strip_whitespace=False 保留空白，避免原文位置错位。
            splitter = RecursiveCharacterTextSplitter(
                chunk_size=chunk_size,
                chunk_overlap=chunk_overlap,
                keep_separator="end",
                strip_whitespace=False,
                separators=["\n", "。", "；", "！", "？", ""],
            )
            # 多读一个字符：未到段落末尾时，切分器会给出下一片，便于找到它的实际起点。
            # 已经对 Document 处理过了 现在是要处理那些超长的段落
            window = body[start : start + chunk_size + 1]
            pieces = splitter.split_text(window)
            current_piece = pieces[0]

            # 4、500 字符并不等于 500 token。加上标题和型号后，再核对完整向量输入的 token 数。
            # 超限就把本轮字符上限减半，再让 LangChain 切一次，直到可用或明确拒绝该文档。
            embedding_input = embedding_text(source, heading, current_piece)
            if len(encoding.encode_ordinary(embedding_input)) <= 800:
                break
            chunk_size //= 2
        else:
            # while 正常耗尽仍没找到合格片段才进入这里；通过上面的 break 会跳过这个 else。
            raise AppError("NEEDS_DOCUMENT_REVIEW", "标题与正文无法放入一条向量输入", 422)

        # 5、保存本轮第一片的位置。这里不是丢弃后面的片段：下面会移动 start，再循环处理后文。
        end = start + len(current_piece)
        if not spans or end > spans[-1][1]:
            spans.append((start, end))
        if len(spans) > 256:
            raise AppError("NEEDS_DOCUMENT_REVIEW", "当前段落超过片段上限", 422)
        if end == len(body):
            break
        # 6、用 LangChain 给出的下一片确定继续起点；只在本轮允许的重叠范围内查找。
        # find 返回相对于 window 的字符位置。这个位置必须向前推进，且不能跨过尚未处理的文字。
        # 因为限定了查找范围，即使全文有重复句子，也不会错误地跳回前面同名的句子。
        next_offset = window.find(pieces[1], max(1, len(current_piece) - chunk_overlap))
        if not 0 < next_offset <= len(current_piece):
            raise AppError("KNOWLEDGE_LOCATION_INVALID", "无法将下一片准确定位到原文", 422)
        start += next_offset
    return spans
