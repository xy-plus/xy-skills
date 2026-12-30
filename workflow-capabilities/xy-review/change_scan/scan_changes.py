"""Scan committed changes for small cleanup issues before code review."""
import argparse
import ast
from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile


REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care/xy-repo-map"))

from duplicate_blocks import find_duplicate_windows, merge_ranges  # noqa: E402
from repo_map_lib.git_repository import gitlink_paths, run_git, tracked_paths  # noqa: E402
from repo_map_lib.map_data import file_category_with_skip  # noqa: E402
from repo_map_lib.validate_feature_list.cycle_imports import (  # noqa: E402
    cycle_registry_change_errors,
)
from repo_map_lib.skip_paths.skip_paths import is_skipped_path, read_skip_paths  # noqa: E402


RUFF_RULES = "F401,F841,ERA001,C901,PLR0913,PLR0915"
RUFF_RULES_SET = set(RUFF_RULES.split(","))
# pylint's too-many-lines default is 1000 physical lines.
MAX_FILE_LINES = 1000
CODE_CATEGORIES = {"code", "tests"}
SCANNED_CATEGORIES = {"code", "tests", "docs"}
RUST_TOKENS = re.compile(
    r"//[^\n]*|/\*.*?\*/|"
    r"br(\#*)\".*?\"\1|r(\#*)\".*?\"\2|"
    r"b?\"(?:\\.|[^\"\\])*\"|b?'(?:\\.|[^'\\])*'|"
    r"\b\d[\w.]*|[A-Za-z_][A-Za-z_0-9]*|::|=>|->|==|!=|<=|>=|&&|\|\||[^\s]",
    re.S,
)


class ScanError(Exception):
    """An invalid scan request or a failed required tool."""


@dataclass(frozen=True)
class Hit:
    """One finding; equal tool, rule, and subject in both versions mean the same issue.

    A subject of None could not be identified, so that hit always counts as new.
    """
    tool: str
    rule: str
    path: str
    lines: tuple[int, int]
    message: str
    subject: str | None

    @property
    def id(self):
        return f"{self.tool}:{self.rule}:{self.path}:{self.lines[0]}"

    @property
    def sort_key(self):
        return self.path, self.lines[0], self.tool, self.id, self.message


@dataclass(frozen=True)
class ScanVersion:
    repository: Path
    files: dict[str, tuple[str, bytes]]
    hits: list[Hit]


def _check_result(result, label, accepted_codes):
    if result.returncode not in accepted_codes:
        details = result.stderr.strip() or result.stdout.strip()
        raise ScanError(f"{label} 运行失败（退出码 {result.returncode}）：{details}")
    return result


def _run(command, cwd, label, accepted_codes):
    try:
        result = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as error:
        raise ScanError(f"无法运行 {label}：{error}") from error
    return _check_result(result, label, accepted_codes)


def _git(repository, *arguments, accepted_codes):
    try:
        result = run_git(repository, *arguments, check=False)
    except (OSError, ValueError) as error:
        raise ScanError(f"git {' '.join(arguments[:2])} 运行失败：{error}") from error
    return _check_result(result, f"git {' '.join(arguments[:2])}", accepted_codes)


def _git_output(repository, *arguments):
    return _git(repository, *arguments, accepted_codes=(0,)).stdout


def _regular_tracked_paths(repository):
    gitlinks = gitlink_paths(repository)
    return {
        path for path in tracked_paths(repository)
        if path not in gitlinks
        and not (repository / path).is_symlink()
        and (repository / path).is_file()
    }


def _changed_paths(repository, base, head, regular_files):
    """Map each changed regular file to its base path, or to None when it is new."""
    fields = iter(_git_output(
        repository, "diff", "-M", "--name-status", "-z", base, head
    ).split("\0")[:-1])
    source_paths = {}
    for status in fields:
        old_path = next(fields)
        new_path = next(fields) if status.startswith("R") else old_path
        if status != "R100" and new_path in regular_files:
            source_paths[new_path] = None if status == "A" else old_path
    return dict(sorted(source_paths.items()))


def _repository_and_revision(repository_value, base_value):
    requested = Path(repository_value)
    if not requested.is_absolute():
        raise ScanError("--repo 必须是仓库根目录的绝对路径")
    repository = requested.resolve()
    if not repository.is_dir():
        raise ScanError(f"--repo 不是目录：{repository}")
    top_level = Path(_git_output(repository, "rev-parse", "--show-toplevel").strip()).resolve()
    if repository != top_level:
        raise ScanError(f"--repo 必须指向仓库根目录：{top_level}")
    if _git_output(repository, "status", "--porcelain", "--untracked-files=all"):
        raise ScanError("工作树必须干净（git status --porcelain 有输出）")

    head = _git_output(repository, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if not base_value or base_value.startswith("-"):
        raise ScanError("--base 必须是 HEAD 的祖先提交且不能等于 HEAD")
    base_result = _git(
        repository, "rev-parse", "--verify", f"{base_value}^{{commit}}",
        accepted_codes=(0, 128),
    )
    if base_result.returncode:
        raise ScanError(f"--base 不是有效提交：{base_value}")
    base = base_result.stdout.strip()
    if base == head:
        raise ScanError("--base 不能等于 HEAD")
    ancestry = _git(
        repository, "merge-base", "--is-ancestor", base, head, accepted_codes=(0, 1)
    )
    if ancestry.returncode:
        raise ScanError("--base 必须是 HEAD 的祖先提交")
    return repository, base, head


def _skip_paths(repository, tracked_paths):
    skip_file = repository / "repo-map" / "skip.json"
    if "repo-map/skip.json" not in tracked_paths:
        return ()
    if not skip_file.is_file():
        raise ScanError("repo-map/skip.json 必须是普通文件")
    try:
        return read_skip_paths(repository, tracked_paths)
    except (OSError, ValueError) as error:
        raise ScanError(str(error)) from error


def _archive_base(repository, base, temporary_directory):
    """Export regular tracked files from a commit without creating a worktree."""
    archive_path = Path(temporary_directory) / "base.tar"
    base_repository = Path(temporary_directory) / "base"
    base_repository.mkdir()
    try:
        with archive_path.open("wb") as output:
            result = subprocess.run(
                ["git", "-C", str(repository), "archive", "--format=tar", base],
                stdout=output,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
    except OSError as error:
        raise ScanError(f"无法导出基准版本：{error}") from error
    if result.returncode:
        details = result.stderr.strip()
        raise ScanError(f"导出基准版本失败（退出码 {result.returncode}）：{details}")

    try:
        with tarfile.open(archive_path, "r:") as archive:
            members = []
            for member in archive:
                if {"", ".", ".."}.intersection(member.name.rstrip("/").split("/")):
                    raise ScanError(f"基准版本含不安全路径：{member.name}")
                if member.isfile():
                    members.append(member)
            archive.extractall(base_repository, members=members, filter="data")
    except (OSError, tarfile.TarError) as error:
        raise ScanError(f"无法解开基准版本：{error}") from error

    tracked = {
        path for path in _git_output(
            repository, "ls-tree", "-r", "-z", "--name-only", base
        ).split("\0") if path
    }
    return base_repository, tracked, {member.name for member in members}


def _duplicate_block_hits(files, changed):
    windows = find_duplicate_windows(
        {path: content for path, (_category, content) in files.items()}
    )
    pairs_by_path = defaultdict(list)
    for locations in windows.values():
        for local in locations:
            if local[0] in changed:
                pairs_by_path[local[0]].extend(
                    (local, other) for other in locations if other != local
                )

    hits = []
    for path, pairs in pairs_by_path.items():
        for _path, start, end in merge_ranges(local for local, _other in pairs):
            partners = merge_ranges(
                other for local, other in pairs if start <= local[1] <= end
            )
            locations = ", ".join(
                f"{other_path}:{other_start}-{other_end}"
                for other_path, other_start, other_end in partners
            )
            hits.append(Hit(
                "duplicate-blocks",
                "six-lines-forty-characters",
                path,
                (start, end),
                f"与 {locations} 有逐字重复段；连续 6 行且至少 40 个字母数字",
                "",
            ))
    return hits


def _line_count_hits(files, changed):
    hits = []
    for path in files.keys() & changed:
        count = len(files[path][1].splitlines())
        if count > MAX_FILE_LINES:
            hits.append(Hit(
                "file-lines",
                "over-1000-lines",
                path,
                (MAX_FILE_LINES + 1, count),
                f"文件有 {count} 行，超过 1000 行门槛（pylint too-many-lines 默认值）",
                "",
            ))
    return hits


def _ruff_hits(repository, files, changed):
    paths = sorted(
        path for path in files.keys() & changed
        if Path(path).suffix.lower() == ".py" and files[path][0] in CODE_CATEGORIES
    )
    if not paths:
        return []
    ruff = shutil.which("ruff")
    if ruff is None:
        raise ScanError("缺少必需工具：ruff")
    result = _run(
        # Ruff defaults: complexity > 10, arguments > 5, statements > 50.
        [ruff, "check", "--isolated", "--select", RUFF_RULES,
         "--config", "lint.mccabe.max-complexity=10",
         "--config", "lint.pylint.max-args=5",
         "--config", "lint.pylint.max-statements=50",
         "--output-format", "json", *paths],
        repository,
        "ruff",
        accepted_codes=(0, 1),
    )
    try:
        diagnostics = json.loads(result.stdout or "[]")
    except ValueError as error:
        raise ScanError(f"ruff 输出不是有效 JSON：{error}") from error
    if not isinstance(diagnostics, list):
        raise ScanError("ruff 输出不是诊断数组")
    hits = []
    for diagnostic in diagnostics:
        code = diagnostic.get("code")
        path = os.path.relpath(repository / diagnostic.get("filename", ""), repository)
        if code not in RUFF_RULES_SET or path not in paths:
            continue
        line = diagnostic.get("location", {}).get("row")
        message = diagnostic.get("message")
        if not isinstance(line, int) or not isinstance(message, str):
            raise ScanError("ruff 输出缺少行号或说明")
        hits.append(_ruff_hit(path, code, line, message, files[path][1]))
    return hits


def _ruff_hit(path, code, line, message, content):
    lines = (line, line)
    subject = None
    if code == "ERA001":
        subject = content.splitlines()[line - 1].decode("utf-8").strip()
    elif code in {"F401", "F841"}:
        quoted_name = re.search(r"[`'\"“‘]([^`'\"”’]+)[`'\"”’]", message)
        if quoted_name:
            subject = quoted_name.group(1)
    else:
        try:
            tree = ast.parse(content.decode("utf-8"), filename=path)
        except SyntaxError as error:
            raise ScanError(f"无法解析 Ruff 函数命中所在文件 {path}：{error}") from error
        functions = [
            node for node in ast.walk(tree)
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.lineno <= line <= node.end_lineno
        ]
        if functions:
            function = min(functions, key=lambda node: node.end_lineno - node.lineno)
            lines = function.lineno, function.end_lineno
            subject = function.name
    return Hit("ruff", code, path, lines, f"{code}: {message}", subject)


class _ReplaceLiterals(ast.NodeTransformer):
    def visit_Constant(self, node):
        node.value = "<literal>"
        node.kind = None
        return node


def _python_test_functions(source, path):
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as error:
        raise ScanError(f"无法解析 Python 文件 {path}：{error}") from error
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test")
        ):
            body = _ReplaceLiterals().visit(ast.Module(body=node.body, type_ignores=[]))
            yield node.name, ast.dump(body), node.lineno, node.end_lineno


def _matching_bracket(tokens, opening):
    left = tokens[opening]
    right = ")" if left == "(" else "}"
    depth = 0
    for index in range(opening, len(tokens)):
        if tokens[index] == left:
            depth += 1
        elif tokens[index] == right:
            depth -= 1
            if depth == 0:
                return index
    raise ValueError(f"missing {right}")


def _is_rust_literal(token):
    return token in {"true", "false"} or token[0].isdigit() or token.startswith(
        ('"', "'", 'b"', "b'", 'r"', 'r#', 'br"', 'br#')
    )


def _rust_test_functions(source):
    tokens = [
        (match.group(), match.start())
        for match in RUST_TOKENS.finditer(source)
        if not match.group().startswith(("//", "/*"))
    ]
    words = [token for token, _offset in tokens]
    for index in range(len(words) - 3):
        if words[index:index + 4] != ["#", "[", "test", "]"]:
            continue
        try:
            function_index = words.index("fn", index + 4)
            parameters = words.index("(", function_index + 2)
            parameter_end = _matching_bracket(words, parameters)
            opening = words.index("{", parameter_end + 1)
            closing = _matching_bracket(words, opening)
        except ValueError:
            continue
        body = [
            "<literal>" if _is_rust_literal(token) else token
            for token in words[opening:closing + 1]
        ]
        name = words[function_index + 1]
        line_start = source.count("\n", 0, tokens[function_index][1]) + 1
        line_end = source.count("\n", 0, tokens[closing][1]) + 1
        yield name, " ".join(body), line_start, line_end


def _structural_test_hits(files, changed):
    occurrences = defaultdict(list)
    for path, (category, content) in files.items():
        language = {".py": "Python", ".rs": "Rust"}.get(Path(path).suffix.lower())
        if category not in CODE_CATEGORIES or language is None:
            continue
        source = content.decode("utf-8", errors="replace")
        # Line numbers count a lone carriage return as a line ending, as text mode does.
        source = source.replace("\r\n", "\n").replace("\r", "\n")
        functions = (
            _python_test_functions(source, path)
            if language == "Python" else _rust_test_functions(source)
        )
        for name, structure, line_start, line_end in functions:
            occurrences[language, structure].append((path, line_start, line_end, name))

    hits = []
    for (language, _structure), members in occurrences.items():
        if len(members) < 2:
            continue
        for path, line_start, line_end, name in members:
            if path not in changed:
                continue
            others = sorted(
                f"{other_path}:{other_line}"
                for other_path, other_line, _other_end, _other_name in members
                if (other_path, other_line) != (path, line_start)
            )
            hits.append(Hit(
                "structural-tests",
                f"{language}:{name}",
                path,
                (line_start, line_end),
                f"{language} 测试 {name} 去掉字面量后结构相同；其他位置：{', '.join(others)}",
                "",
            ))
    return hits


def _unchanged_line_segments(old_scan, old_path, new_scan, new_path):
    """List (first new line, last new line, first old line) of runs Git sees as unchanged."""
    result = _run(
        [
            "git", "diff", "--no-index", "--no-ext-diff", "--no-textconv",
            "--no-color", "--unified=0", "--",
            str(old_scan.repository / old_path), str(new_scan.repository / new_path),
        ],
        new_scan.repository,
        "git diff",
        accepted_codes=(0, 1),
    )
    segments = []
    old_next = new_next = 1
    for header in re.finditer(
        r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", result.stdout, re.MULTILINE
    ):
        old_start, old_count, new_start, new_count = (
            1 if number is None else int(number) for number in header.groups()
        )
        # A count of zero names the line before the change.
        old_start += old_count == 0
        new_start += new_count == 0
        segments.append((new_next, new_start - 1, old_next))
        old_next, new_next = old_start + old_count, new_start + new_count

    old_line_count = len(old_scan.files[old_path][1].splitlines())
    new_line_count = len(new_scan.files[new_path][1].splitlines())
    if old_line_count - old_next == new_line_count - new_next:
        segments.append((new_next, new_line_count, old_next))
    return segments


def _most_overlapping_hit(new_hit, candidates, segments):
    """Return the base hit sharing most lines with an unchanged block, unless several tie."""
    start, end = new_hit.lines
    offset = next(
        (old_first - first for first, last, old_first in segments
         if first <= start and end <= last),
        None,
    )
    if offset is None:
        return None
    shared_lines = [
        min(end + offset, old_hit.lines[1]) - max(start + offset, old_hit.lines[0]) + 1
        for old_hit in candidates
    ]
    greatest = max(shared_lines)
    if greatest <= 0 or shared_lines.count(greatest) > 1:
        return None
    return candidates[shared_lines.index(greatest)]


def _new_issue_hits(old_scan, new_scan, source_paths):
    """Keep the hits that no base hit accounts for; one base hit accounts for at most one."""
    unmatched = sorted(old_scan.hits, key=lambda hit: hit.sort_key)
    segments = {}
    new_issues = []
    for hit in sorted(new_scan.hits, key=lambda hit: hit.sort_key):
        old_path = source_paths[hit.path]
        candidates = [
            old_hit for old_hit in unmatched
            if (old_hit.tool, old_hit.rule, old_hit.path) == (hit.tool, hit.rule, old_path)
        ]
        if hit.tool == "duplicate-blocks" and candidates:
            if hit.path not in segments:
                segments[hit.path] = _unchanged_line_segments(
                    old_scan, old_path, new_scan, hit.path
                )
            match = _most_overlapping_hit(hit, candidates, segments[hit.path])
        else:
            match = next(
                (old_hit for old_hit in candidates
                 if hit.subject is not None and old_hit.subject == hit.subject),
                None,
            )
        if match is None:
            new_issues.append(hit)
        else:
            unmatched.remove(match)
    return new_issues


def _scan_version(repository, regular_files, skip_paths, changed):
    """Load every code, test, and document file, then collect the hits in changed ones."""
    files = {}
    for path in regular_files:
        category = file_category_with_skip(repository, path, skip_paths)
        if category in SCANNED_CATEGORIES:
            try:
                files[path] = category, (repository / path).read_bytes()
            except OSError as error:
                raise ScanError(f"无法读取 Git 跟踪文件 {path}：{error}") from error
    return ScanVersion(repository, files, [
        *_duplicate_block_hits(files, changed),
        *_line_count_hits(files, changed),
        *_ruff_hits(repository, files, changed),
        *_structural_test_hits(files, changed),
    ])


def _output_hits(hits):
    """Turn hits into JSON objects, numbering a repeated id from its second use on."""
    uses = Counter()
    output = []
    for hit in hits:
        uses[hit.id] += 1
        output.append({
            "id": hit.id if uses[hit.id] == 1 else f"{hit.id}:{uses[hit.id]}",
            "tool": hit.tool,
            "path": hit.path,
            "line": hit.lines[0],
            "lines": list(hit.lines),
            "message": hit.message,
        })
    return output


def scan_repository(repository_value, base_value):
    repository, base, head = _repository_and_revision(repository_value, base_value)
    regular_files = _regular_tracked_paths(repository)
    try:
        cycle_registry_errors = cycle_registry_change_errors(repository, base, head)
    except (OSError, ValueError) as error:
        raise ScanError(str(error)) from error
    if cycle_registry_errors:
        raise ScanError("\n".join(cycle_registry_errors))
    source_paths = _changed_paths(repository, base, head, regular_files)
    with tempfile.TemporaryDirectory(prefix="xy-review-base-") as temporary_directory:
        base_repository, base_tracked, base_regular_files = _archive_base(
            repository, base, temporary_directory
        )
        skip_paths = _skip_paths(base_repository, base_tracked)
        source_paths = {
            path: old_path for path, old_path in source_paths.items()
            if not is_skipped_path(path, skip_paths)
        }
        old_scan = _scan_version(
            base_repository,
            base_regular_files,
            skip_paths,
            base_regular_files.intersection(source_paths.values()),
        )
        new_scan = _scan_version(repository, regular_files, skip_paths, source_paths)
        hits = _new_issue_hits(old_scan, new_scan, source_paths)
    return {
        "repo": str(repository),
        "base": base,
        "head": head,
        "changed": list(source_paths),
        "hits": _output_hits(hits),
    }


def main(argv):
    parser = argparse.ArgumentParser(description="扫描已提交改动中的清理命中")
    parser.add_argument("--repo", required=True, help="仓库根目录的绝对路径")
    parser.add_argument("--base", required=True, help="本轮基准提交")
    arguments = parser.parse_args(argv[1:])
    try:
        document = scan_repository(arguments.repo, arguments.base)
    except ScanError as error:
        print(str(error), file=sys.stderr)
        return 1
    print(json.dumps(document, ensure_ascii=False, sort_keys=True, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
