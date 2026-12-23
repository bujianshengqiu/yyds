"""离线调试后台进程。使用同一套正式任务执行流程，模型选择与本机调试工作台保持一致。"""

from app.worker import run_cli
from tests.case_investigation.demo_runtime import classroom_resources

if __name__ == "__main__":
    run_cli(classroom_resources)
