"""模型输出 JSON 的清洗工具：去掉```json 代码围栏后再交给 Pydantic 解析。

真实大模型（百炼 Qwen 系列）在要求"只输出 JSON"时，仍有一定概率把结果包在
Markdown 代码块里，例如：

    ```json
    {"progressCode": "REFUNDED"}
    ```

而 Pydantic 的 model_validate_json 和 json.loads 都只接受纯 JSON 文本，
遇到围栏会直接报解析失败。这里的清洗只处理"外层围栏"这一种确定性的格式差异，
不改动 JSON 内部内容，也不做任何猜测性修补：

1、如果去掉空白后以 ``` 开头，就去掉首行的 ``` 或 ```json 标记；
2、如果末尾有配对的 ``` 结尾行，一并去掉；
3、其余原样返回，让真正的格式错误继续抛错，不被这里掩盖。
"""

from __future__ import annotations

# 常见的围栏开头写法：```json、```JSON、```（后面可能还有语言标记）。
FENCE = "```"


def strip_json_fence(text: str) -> str:
    """去掉模型输出外层的 Markdown 代码围栏。

    参数: text 是模型答复原文，可能带也可能不带代码围栏。
    返回: 去掉围栏后的文本；没有围栏时原样返回（前后空白会保留，由调用方决定是否处理）。

    只剥一层围栏：如果模型套了两层，说明输出本身不可信，应当让解析报错，
    而不是在这里无限递归剥到"看起来能解析"为止。
    """

    stripped = text.strip()
    if not stripped.startswith(FENCE):
        return text
    # 1、去掉开头的围栏行：```json 或 ``` 都可能，语言标记不带空格。
    lines = stripped.splitlines()
    lines = lines[1:]
    # 2、去掉结尾的围栏行（模型通常闭合，但漏写闭合时不该因此失败）。
    if lines and lines[-1].strip() == FENCE:
        lines = lines[:-1]
    return "\n".join(lines)


def model_json_text(text: str) -> str:
    """把模型答复整理成可直接解析的 JSON 文本。

    参数: text 是模型答复原文。
    返回: 去围栏并去掉首尾空白的文本。

    单独抽成一个函数，是为了让调用处读起来只有一句"先清洗再解析"，
    不把围栏细节散落到每个解析点。
    """

    return strip_json_fence(text).strip()
