"""按 Git 暂存区中的 blob 字节数检查被跟踪文件。

检查 index 中的 blob，因为已暂存但未提交的内容也必须受闸检查；不读工作树文件。
白名单也只读 index 中的版本，避免工作树里尚未暂存的内容改变本次检查结果。
检查器无法核实例外是否经过用户批准，这项把关依靠仓库规范和代码审查。
"""

import argparse
import json
import os
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any


LIMIT = 100_000
ALLOWLIST_CAP = 400_000
ALLOWLIST_PATH = "large-file-allowlist.json"


class CheckerError(Exception):
    """表示 Git 或仓库环境无法检查。"""


@dataclass(frozen=True)
class IndexEntry:
    path: str
    mode: str
    object_id: str


@dataclass(frozen=True)
class Violation:
    path: str
    size: int
    reason: str


@dataclass(frozen=True)
class JsonObject:
    pairs: list[tuple[str, Any]]


def run_git(repository: Path, *arguments: str, input_data: bytes | None = None) -> bytes:
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            input=input_data,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        raise CheckerError(f"无法运行 git：{error}") from error

    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise CheckerError(detail or f"git 命令失败，退出码 {result.returncode}")
    return result.stdout


def repository_root(repository_argument: str) -> Path:
    if not os.path.isabs(repository_argument):
        raise CheckerError("参数错误：--repo 必须是仓根绝对路径")

    try:
        repository = Path(repository_argument).resolve(strict=True)
    except OSError as error:
        raise CheckerError(f"参数错误：无法访问 --repo 路径：{error}") from error

    git_root_text = run_git(repository, "rev-parse", "--show-toplevel").decode(
        "utf-8", errors="replace"
    ).strip()
    git_root = Path(git_root_text).resolve()
    if repository != git_root:
        raise CheckerError("参数错误：--repo 必须等于 git 仓库根目录")
    return repository


def read_index(repository: Path) -> list[IndexEntry]:
    output = run_git(repository, "ls-files", "-s", "-z")
    entries: list[IndexEntry] = []
    for record in output.split(b"\0"):
        if not record:
            continue
        try:
            metadata, raw_path = record.split(b"\t", 1)
            mode, object_id, _stage = metadata.split(b" ", 2)
        except ValueError as error:
            raise CheckerError("无法解析 git ls-files -s -z 的输出") from error
        entries.append(
            IndexEntry(
                path=os.fsdecode(raw_path),
                mode=mode.decode("ascii"),
                object_id=object_id.decode("ascii"),
            )
        )
    return entries


def read_blob_sizes(repository: Path, entries: list[IndexEntry]) -> dict[str, int]:
    object_ids = sorted(
        {entry.object_id for entry in entries if entry.mode != "160000"}
    )
    if not object_ids:
        return {}

    output = run_git(
        repository,
        "cat-file",
        "--batch-check",
        input_data=("\n".join(object_ids) + "\n").encode("ascii"),
    )
    sizes: dict[str, int] = {}
    for line in output.splitlines():
        fields = line.split()
        if len(fields) != 3 or fields[1] != b"blob":
            raise CheckerError("git cat-file --batch-check 未返回预期的 blob 信息")
        try:
            sizes[fields[0].decode("ascii")] = int(fields[2])
        except (UnicodeDecodeError, ValueError) as error:
            raise CheckerError("无法解析 git cat-file --batch-check 的输出") from error
    if len(sizes) != len(object_ids):
        raise CheckerError("git cat-file --batch-check 返回的 blob 数量不完整")
    return sizes


def read_allowlist(repository: Path, paths: set[str]) -> bytes | None:
    if ALLOWLIST_PATH not in paths:
        return None
    return run_git(repository, "show", f":{ALLOWLIST_PATH}")


def invalid_json_constant(value: str) -> None:
    raise ValueError(f"非法 JSON 常量：{value}")


def path_size(path: str, entries_by_path: dict[str, list[IndexEntry]], sizes: dict[str, int]) -> int:
    entries = entries_by_path.get(path, [])
    blob_sizes = [sizes[entry.object_id] for entry in entries if entry.mode != "160000"]
    return max(blob_sizes, default=0)


def display_path(path: str) -> str:
    return "".join(
        character
        if character.isprintable()
        else character.encode("unicode_escape").decode("ascii")
        for character in path
    )


def parse_allowlist(data: bytes) -> tuple[list[tuple[str, Any]], list[Violation]]:
    try:
        parsed = json.loads(
            data.decode("utf-8"),
            object_pairs_hook=JsonObject,
            parse_constant=invalid_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as error:
        return [], [
            Violation(
                ALLOWLIST_PATH,
                len(data),
                f"白名单 JSON 格式不合法：{error}",
            )
        ]
    if not isinstance(parsed, JsonObject):
        return [], [
            Violation(ALLOWLIST_PATH, len(data), "白名单顶层必须是 JSON 对象")
        ]
    return parsed.pairs, []


def validate_allowlist_pairs(
    pairs: list[tuple[str, Any]],
    index_paths: set[str],
    entries_by_path: dict[str, list[IndexEntry]],
    blob_sizes: dict[str, int],
) -> list[Violation]:
    violations: list[Violation] = []
    seen_paths: set[str] = set()
    for path, reason in pairs:
        size = path_size(path, entries_by_path, blob_sizes)
        if path in seen_paths:
            violations.append(Violation(path, size, "白名单包含重复键"))
        seen_paths.add(path)

        if path not in index_paths:
            violations.append(
                Violation(path, 0, "白名单路径不在 index 中（没有对应 blob）")
            )
        if not isinstance(reason, str):
            violations.append(Violation(path, size, "白名单理由必须是字符串"))
        elif not reason.strip():
            violations.append(Violation(path, size, "白名单理由不能为空或只含空白"))
    return violations


def check_blob_sizes(
    entries: list[IndexEntry],
    blob_sizes: dict[str, int],
    allowlist_paths: set[str],
) -> list[Violation]:
    violations: list[Violation] = []
    for entry in entries:
        if entry.mode == "160000":
            continue
        size = blob_sizes[entry.object_id]
        if entry.path in allowlist_paths:
            if size <= LIMIT:
                violations.append(
                    Violation(entry.path, size, "文件不超过 100,000 字节，不再需要白名单例外")
                )
            elif size > ALLOWLIST_CAP:
                violations.append(
                    Violation(entry.path, size, "白名单文件超过 400,000 字节上限")
                )
        elif size > LIMIT:
            violations.append(
                Violation(entry.path, size, "文件超过 100,000 字节且未列入白名单")
            )
    return violations


def check(repository_argument: str) -> list[Violation]:
    repository = repository_root(repository_argument)
    entries = read_index(repository)
    entries_by_path: dict[str, list[IndexEntry]] = {}
    for entry in entries:
        entries_by_path.setdefault(entry.path, []).append(entry)
    index_paths = set(entries_by_path)
    blob_sizes = read_blob_sizes(repository, entries)
    allowlist_data = read_allowlist(repository, index_paths)

    if allowlist_data is None:
        allowlist_pairs: list[tuple[str, Any]] = []
        violations: list[Violation] = []
    else:
        allowlist_pairs, violations = parse_allowlist(allowlist_data)

    allowlist_paths = {path for path, _reason in allowlist_pairs}
    violations.extend(
        validate_allowlist_pairs(
            allowlist_pairs,
            index_paths,
            entries_by_path,
            blob_sizes,
        )
    )

    violations.extend(check_blob_sizes(entries, blob_sizes, allowlist_paths))

    return violations


def main() -> int:
    parser = argparse.ArgumentParser(
        add_help=False,
        allow_abbrev=False,
        description="检查 Git index 中被跟踪文件的 blob 大小。",
    )
    parser.add_argument("--repo", required=True, help="仓库根绝对路径")
    arguments = parser.parse_args()

    try:
        violations = check(arguments.repo)
    except CheckerError as error:
        print(str(error), file=sys.stderr)
        return 2

    for violation in violations:
        print(
            f"违规：{display_path(violation.path)}（{violation.size} 字节）：{violation.reason}",
            file=sys.stderr,
        )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
