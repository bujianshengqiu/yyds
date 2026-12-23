"""模型输出围栏清洗的单元测试。

真实百炼模型在"只输出JSON"的要求下仍会把结果包进 Markdown 代码块，
这里固定住清洗行为：能剥掉一层围栏，但不掩盖真正的格式错误。
"""

from app.model_output import model_json_text, strip_json_fence


def test_plain_json_untouched() -> None:
    """没有围栏时原样返回，不引入多余改动。"""

    text = '{"progressCode": "REFUNDED"}'
    assert model_json_text(text) == text


def test_json_fence_removed() -> None:
    """```json 围栏被剥掉，内部JSON保持原样。"""

    text = '```json\n{"progressCode": "REFUNDED"}\n```'
    assert model_json_text(text) == '{"progressCode": "REFUNDED"}'


def test_bare_fence_removed() -> None:
    """不带语言标记的 ``` 围栏同样能剥掉。"""

    text = '```\n[{"taskId": "T1"}]\n```'
    assert model_json_text(text) == '[{"taskId": "T1"}]'


def test_uppercase_fence_marker_removed() -> None:
    """围栏语言标记大小写不影响识别。"""

    text = '```JSON\n{"a": 1}\n```'
    assert model_json_text(text) == '{"a": 1}'


def test_unclosed_fence_still_stripped() -> None:
    """模型漏写闭合围栏时也要能解析，否则一次格式疏忽就废掉整轮调查。"""

    text = '```json\n{"a": 1}'
    assert model_json_text(text) == '{"a": 1}'


def test_surrounding_blank_lines_trimmed() -> None:
    """前后空行不影响解析。"""

    text = '\n\n```json\n{"a": 1}\n```\n\n'
    assert model_json_text(text) == '{"a": 1}'


def test_non_json_text_kept_as_is() -> None:
    """普通文本原样返回，让上层按既有错误码处理，不在清洗层吞掉错误。"""

    text = "模型这次没有给出JSON"
    assert strip_json_fence(text) == text
