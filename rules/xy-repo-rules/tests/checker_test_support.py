"""为检查器命令行测试隔离 Git 配置。"""

import subprocess
from collections.abc import Mapping, Sequence


def run_checker_command(
    command: Sequence[str],
    environment: Mapping[str, str],
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        env=environment,
    )
