"""在独立解释器中运行对照样本，确保导入本次指定的 app。"""

import io
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path

import pytest


def run_old_probe(probe_file, inputs=None):
    """参数: 对照脚本的文件名、可选 JSON 合成样本。返回: 对照样本的 JSON 结果。"""
    location = os.getenv("QH_BASELINE_REPO")
    if not location:
        pytest.skip("可选历史对照需要设置 QH_BASELINE_REPO")
    repository = Path(location).resolve()
    # 只读取指定分支已跟踪的 app 文件。样本在临时目录执行，不需要项目环境文件。
    snapshot = subprocess.check_output(
        [
            "git",
            "-c",
            f"safe.directory={repository.as_posix()}",
            "archive",
            "--format=zip",
            os.getenv("QH_BASELINE_REF", "HEAD"),
            "app",
        ],
        cwd=repository,
    )
    temp_base = Path(tempfile.gettempdir()).resolve()
    with tempfile.TemporaryDirectory(prefix="qinghe-baseline-compare-", dir=temp_base) as temp:
        root = Path(temp).resolve()
        assert root.parent == temp_base and root.name.startswith("qinghe-baseline-compare-")
        with zipfile.ZipFile(io.BytesIO(snapshot)) as archive:
            assert all((root / item).resolve().is_relative_to(root) for item in archive.namelist())
            archive.extractall(root)
        launch = "import runpy,sys; runpy.run_path(sys.argv[1],run_name='__main__')"
        result = subprocess.check_output(
            [sys.executable, "-B", "-c", launch, str(Path(probe_file).resolve())],
            cwd=root,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONDONTWRITEBYTECODE": "1"},
            input=json.dumps(inputs, ensure_ascii=True),
            text=True,
            encoding="utf-8",
        )
    return json.loads(result)
