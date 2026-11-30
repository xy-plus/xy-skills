"""检查工作树与暂存区中的 TODO.md 状态标记。

工作树读取已跟踪文件和未被忽略的新文件，因为 TODO 应反映当前给人看的内容。
检查器只挡状态标记，不推断正文叙述是否已经做完；没有标记的完成事项仍需靠规范和审查发现。
业务状态恰好收住分句时也可能被挡，可改写成“关着”“关掉后”。缩进行一律当正文查；代码示例写在围栏里。
围栏只跟踪引用层级和列表项内容缩进，因为 TODO 只需跳过代码示例、不能屏蔽正文；不实现完整 CommonMark。
各仓闸只传 xy-skills 路径，因此检出身份由检查器在一处核验；五个闸不各自重复 git 检查，也不引入护栏计数。
"""

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import stat
import subprocess
import sys


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care" / "xy-repo-map"))
try:
    from repo_map_lib.git_repository import (  # noqa: E402
        ArgumentError,
        require_repository_root,
        run_git,
    )
except ImportError as error:
    if __name__ == "__main__":
        print(
            "检查器不在 xy-skills 检出根里：无法导入共用 Git 辅助："
            f"{error}",
            file=sys.stderr,
        )
        raise SystemExit(2) from None
    raise


STATUS_WORDS = (
    "已经完成",
    "已完成",
    "已经关闭",
    "已关闭",
    "已经解决",
    "已解决",
    "已收尾",
    "已结案",
    "结案",
    "已办结",
    "已做完",
    "已搞定",
    "已了结",
    "已闭环",
)
MARK_WORDS = STATUS_WORDS + ("完成", "关闭", "解决", "收尾", "done")
STATUS_WORD_PATTERN = "(?:" + "|".join(re.escape(word) for word in STATUS_WORDS) + ")"
MARK_WORDS_WITHOUT_DONE = MARK_WORDS[:-1]
MARK_LABEL_PATTERN = "(?:" + "|".join(
    re.escape(word) for word in MARK_WORDS_WITHOUT_DONE
) + "|done)"
MARK_PATTERN = "(?:" + "|".join(
    re.escape(word) for word in MARK_WORDS_WITHOUT_DONE
) + "|(?<![A-Za-z0-9_])done(?![A-Za-z0-9_]))"
EMPHASIZED_MARK_PATTERN = (
    rf"(?:\*\*{MARK_LABEL_PATTERN}\*\*|__{MARK_LABEL_PATTERN}__|"
    rf"\*{MARK_LABEL_PATTERN}\*|_{MARK_LABEL_PATTERN}_)"
)
MARKER_WITH_EMPHASIS_PATTERN = rf"(?:{EMPHASIZED_MARK_PATTERN}|{MARK_PATTERN})"
CLAUSE_PUNCTUATION_PATTERN = r"(?:[，,。；;：:！!？?]|\.)"
SENTENCE_END_PATTERN = r"(?:[。；;！!？?]|\.)"
LINE_BREAK_PATTERN = re.compile(r"\r\n|\r|\n")
NON_REGULAR_INDEX_MODES = {"120000", "160000"}
CHECKER_IDENTITY_GIT_ARGUMENTS = (
    "rev-parse",
    "--show-toplevel",
    "--path-format=absolute",
    "--git-common-dir",
)


@dataclass(frozen=True)
class Rule:
    name: str
    pattern: re.Pattern[str]
    why: str


@dataclass(frozen=True)
class TextHit:
    line_number: int
    rule: str
    original: str


@dataclass(frozen=True)
class TodoViolation:
    path: str
    line_number: int
    rule: str
    original: str
    staged: bool = False


@dataclass(frozen=True)
class ListItemContainer:
    content_indent: int
    identity: int


@dataclass(frozen=True)
class FencedContainer:
    marker: str
    length: int
    quote_depth: int
    list_item_ids: tuple[int, ...]
    list_indent: int


RULE_CHECKBOX = Rule(
    "复选框",
    re.compile(r"^[ \t]*(?:[-+*]|\d+[.)])[ \t]+\[[xX]\](?:[ \t]|$)"),
    "打勾就是把做完的内容留在 TODO 里。",
)
RULE_STRIKETHROUGH = Rule(
    "删除线",
    re.compile(r"~~|<(?:del\b|strike\b|s(?:\s|>))", re.IGNORECASE),
    "划掉会把做完的内容留在 TODO 里。",
)
RULE_CHECKMARK = Rule(
    "勾号",
    re.compile(r"✅|☑"),
    "勾号表示完成状态。",
)
RULE_STATUS_LABEL = Rule(
    "状态标签",
    re.compile(
        rf"(?:{EMPHASIZED_MARK_PATTERN}|"
        rf"（\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*）|"
        rf"\(\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*\)|"
        rf"【\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*】|"
        rf"\[\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*\](?![ \t]*(?:\(|:))|"
        rf"^[ \t]*(?:#{{1,6}}[ \t]+)?(?:(?:[-+*]|\d+[.)])[ \t]+)?"
        rf"{MARKER_WITH_EMPHASIS_PATTERN}[：:]|"
        rf"(?<=\|)[ \t]*{MARKER_WITH_EMPHASIS_PATTERN}[：:])",
        re.IGNORECASE,
    ),
    "括号、条目开头或单独强调的标记是在给条目标状态。",
)
# 用户批准保留此规则，以免漏过正文中的完成叙述；个别业务场景可调整措辞。
RULE_STATUS_CLAUSE = Rule(
    "状态词收住分句",
    re.compile(
        rf"(?:{STATUS_WORD_PATTERN}|(?<![A-Za-z0-9_])done(?![A-Za-z0-9_]))"
        rf"(?=[ \t*_]*(?:{CLAUSE_PUNCTUATION_PATTERN}|\)|）|\||$))",
        re.IGNORECASE,
    ),
    "状态词作谓语收住分句时，就是在报告已完成部分。",
)
RULE_CLOSURE_STATE = Rule(
    "关闭作条目状态",
    re.compile(
        rf"关闭条件|后[ \t*_]*关闭(?=[ \t*_]*(?:{SENTENCE_END_PATTERN}|\)|）|$))|"
        rf"关闭(?:本条|此条|该条|其他项|其余项)"
    ),
    "把条目称作可关闭或保留关闭条件，会留下已做完内容。",
)
RULES = (
    RULE_CHECKBOX,
    RULE_STRIKETHROUGH,
    RULE_CHECKMARK,
    RULE_STATUS_LABEL,
    RULE_STATUS_CLAUSE,
    RULE_CLOSURE_STATE,
)


def _blank_range(
    text: str,
    characters: list[str],
    masked: list[bool],
    start: int,
    end: int,
) -> None:
    for position in range(start, end):
        if text[position] not in "\r\n":
            characters[position] = " "
            masked[position] = True


def _line_ranges(text: str):
    start = 0
    for newline in LINE_BREAK_PATTERN.finditer(text):
        yield start, newline.end(), newline.start()
        start = newline.end()
    if start < len(text):
        yield start, len(text), len(text)


def _split_blockquote_prefix(line: str) -> tuple[int, str]:
    quote_depth = 0
    while True:
        prefix = re.match(r"^ {0,3}> ?", line)
        if prefix is None:
            return quote_depth, line
        quote_depth += 1
        line = line[prefix.end() :]


def _line_after_list_containers(
    line: str,
    containers: list[ListItemContainer],
    next_identity: int,
) -> tuple[str, int]:
    marker = re.match(r"^( *)([-+*]|\d{1,9}[.)])( {1,4})", line)
    if marker is not None:
        marker_column = marker.start(2)
        while containers and marker_column < containers[-1].content_indent:
            containers.pop()
        content_indent = marker_column + len(marker.group(2)) + len(marker.group(3))
        containers.append(ListItemContainer(content_indent, next_identity))
        return line[marker.end() :], next_identity + 1

    if line.strip():
        indentation = len(line) - len(line.lstrip(" "))
        while containers and indentation < containers[-1].content_indent:
            containers.pop()
    if containers:
        return line[containers[-1].content_indent :], next_identity
    return line, next_identity


def _fence_container_ended(
    quote_depth: int,
    line: str,
    list_containers: list[ListItemContainer],
    container: FencedContainer,
) -> bool:
    if quote_depth < container.quote_depth:
        return True
    if tuple(item.identity for item in list_containers) != container.list_item_ids:
        return True
    if quote_depth == container.quote_depth and container.list_indent and line.strip():
        indentation = len(line) - len(line.lstrip(" "))
        return indentation < container.list_indent
    return False


def _fence_closes(line: str, container: FencedContainer) -> bool:
    return re.fullmatch(
        rf" {{0,3}}{re.escape(container.marker)}{{{container.length},}}[ \t]*",
        line,
    ) is not None


def _mask_fenced_code(text: str, characters: list[str], masked: list[bool]) -> None:
    list_containers: list[ListItemContainer] = []
    active_fence: FencedContainer | None = None
    current_quote_depth: int | None = None
    next_identity = 0
    for start, end, content_end in _line_ranges(text):
        quote_depth, line = _split_blockquote_prefix(text[start:content_end])
        if active_fence is not None:
            if _fence_container_ended(
                quote_depth,
                line,
                list_containers,
                active_fence,
            ):
                active_fence = None
            else:
                _blank_range(text, characters, masked, start, end)
                if quote_depth == active_fence.quote_depth:
                    content = line[active_fence.list_indent :]
                    if _fence_closes(content, active_fence):
                        active_fence = None
                continue

        if quote_depth != current_quote_depth:
            list_containers.clear()
            current_quote_depth = quote_depth
        content, next_identity = _line_after_list_containers(
            line,
            list_containers,
            next_identity,
        )
        opening = re.match(r"^ {0,3}(`{3,}|~{3,})", content)
        if opening is None:
            continue
        active_fence = FencedContainer(
            opening.group(1)[0],
            len(opening.group(1)),
            quote_depth,
            tuple(container.identity for container in list_containers),
            list_containers[-1].content_indent if list_containers else 0,
        )
        _blank_range(text, characters, masked, start, end)


def _mask_inline_code(
    text: str,
    characters: list[str],
    masked: list[bool],
) -> None:
    position = 0
    while position < len(text):
        if masked[position] or text[position] != "`":
            position += 1
            continue
        run_end = position + 1
        while run_end < len(text) and text[run_end] == "`" and not masked[run_end]:
            run_end += 1
        run_length = run_end - position
        search = run_end
        closing_end = -1
        while search < len(text) and not masked[search]:
            if text[search] != "`":
                search += 1
                continue
            candidate_end = search + 1
            while candidate_end < len(text) and text[candidate_end] == "`":
                candidate_end += 1
            if candidate_end - search == run_length:
                closing_end = candidate_end
                break
            search = candidate_end
        if closing_end >= 0:
            _blank_range(text, characters, masked, position, closing_end)
            position = closing_end
        else:
            position = run_end


def _link_target_end(text: str, masked: list[bool], start: int) -> int:
    search = start + 2
    depth = 1
    in_angle_target = False
    while search < len(text) and text[search] not in "\r\n":
        if masked[search]:
            search += 1
        elif text[search] == "\\":
            search += 2
        else:
            character = text[search]
            if character == "<":
                in_angle_target = True
            elif character == ">":
                in_angle_target = False
            elif not in_angle_target and character in "()":
                depth += 1 if character == "(" else -1
                if depth == 0:
                    return search
            search += 1
    return -1


def _mask_link_targets(text: str, characters: list[str], masked: list[bool]) -> None:
    position = 0
    while position + 1 < len(text):
        is_target = (
            not masked[position]
            and text[position] == "]"
            and not masked[position + 1]
            and text[position + 1] == "("
        )
        end = _link_target_end(text, masked, position) if is_target else -1
        if end >= 0:
            _blank_range(text, characters, masked, position + 2, end)
            position = end + 1
        else:
            position += 1


def _normalize_reference_label(label: str) -> str:
    return re.sub(r"\s+", " ", label.strip()).casefold()


def _is_reference_destination_line(line: str) -> bool:
    return re.fullmatch(
        r" {0,3}(?:<[^<> \t\r\n]+>|[^<> \t\r\n]+)"
        r"(?:[ \t]+(?:\"[^\"\r\n]*\"|'[^'\r\n]*'|\([^()\r\n]*\)))?"
        r"[ \t]*",
        line,
    ) is not None


def _next_reference_target_range(
    text: str,
    lines: list[tuple[int, int, int]],
    line_index: int,
    definition_start: int,
    definition: re.Match[str],
) -> tuple[int, int] | None:
    content_end = lines[line_index][2]
    if text[definition_start + definition.end() : content_end].strip(" \t"):
        return None
    if line_index + 1 >= len(lines):
        return None
    target_start, target_end, target_content_end = lines[line_index + 1]
    target_line = text[target_start:target_content_end]
    if _is_reference_destination_line(target_line):
        return target_start, target_end
    return None


def _mask_reference_targets(
    text: str,
    characters: list[str],
    masked: list[bool],
    reference_label_spans: list[tuple[int, int]],
) -> None:
    lines = list(_line_ranges(text))
    definitions: set[str] = set()
    definition_matches: dict[int, re.Match[str]] = {}
    for start, _end, content_end in lines:
        line = text[start:content_end]
        definition = re.match(r"^ {0,3}\[([^\]\r\n]+)\]:", line)
        if definition and not any(masked[start:content_end]):
            definitions.add(_normalize_reference_label(definition.group(1)))
            definition_matches[start] = definition

    for line_index, (start, end, content_end) in enumerate(lines):
        line = text[start:content_end]
        definition = definition_matches.get(start)
        if definition:
            _blank_range(text, characters, masked, start + definition.end(), end)
            target_range = _next_reference_target_range(
                text,
                lines,
                line_index,
                start,
                definition,
            )
            if target_range is not None and not any(
                masked[target_range[0] : target_range[1]]
            ):
                _blank_range(text, characters, masked, *target_range)

        for label in re.finditer(r"(?<!\\)\[([^\]\r\n]*)\]", line):
            label_start = start + label.start()
            label_end = start + label.end()
            if any(masked[label_start:label_end]):
                continue
            following = line[label.end() :]
            following_reference = re.match(r"\[([^\]\r\n]*)\]", following)
            is_full_reference = following_reference is not None
            is_shortcut_reference = (
                _normalize_reference_label(label.group(1)) in definitions
            )
            if is_full_reference:
                reference_label_spans.append((label_start, label_end))
                second_start = label_end
                reference_label_spans.append(
                    (second_start, second_start + following_reference.end())
                )
            elif is_shortcut_reference:
                reference_label_spans.append((label_start, label_end))


def _mask_autolinks(text: str, characters: list[str], masked: list[bool]) -> None:
    position = 0
    while position < len(text):
        if masked[position] or text[position] != "<":
            position += 1
            continue
        close = text.find(">", position + 1)
        if close < 0 or LINE_BREAK_PATTERN.search(text, position, close):
            position += 1
            continue
        address = text[position + 1 : close]
        is_uri = re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^ \t<>]+", address)
        is_email = re.fullmatch(r"[^ \t<>@]+@[^ \t<>@]+", address)
        if is_uri or is_email:
            _blank_range(text, characters, masked, position, close + 1)
            position = close + 1
        else:
            position += 1


def _mask_bare_urls(text: str, characters: list[str], masked: list[bool]) -> None:
    urls = re.finditer(r"(?i)(?:https?://|ftp://|www\.)[^\s<>()]+", text)
    for url in urls:
        if not any(masked[url.start() : url.end()]):
            _blank_range(text, characters, masked, url.start(), url.end())


def strip_markdown_skips(
    text: str,
    reference_label_spans: list[tuple[int, int]] | None = None,
) -> str:
    characters = list(text)
    masked = [False] * len(text)
    _mask_fenced_code(text, characters, masked)
    _mask_inline_code(text, characters, masked)
    _mask_link_targets(text, characters, masked)
    _mask_reference_targets(
        text,
        characters,
        masked,
        reference_label_spans if reference_label_spans is not None else [],
    )
    _mask_autolinks(text, characters, masked)
    _mask_bare_urls(text, characters, masked)
    return "".join(characters)


def scan_todo_text(text: str) -> list[TextHit]:
    reference_label_spans: list[tuple[int, int]] = []
    searchable = strip_markdown_skips(text, reference_label_spans)
    original_lines = LINE_BREAK_PATTERN.split(text)
    searchable_lines = LINE_BREAK_PATTERN.split(searchable)
    line_starts = [
        0,
        *(newline.end() for newline in LINE_BREAK_PATTERN.finditer(searchable)),
    ]
    hits: list[TextHit] = []
    for line_number, (original, line, line_start) in enumerate(
        zip(original_lines, searchable_lines, line_starts), start=1
    ):
        matched_spans: list[tuple[int, int]] = []
        matched_rules: set[str] = set()
        for rule in RULES:
            for match in rule.pattern.finditer(line):
                span = match.span()
                absolute_span = (line_start + span[0], line_start + span[1])
                if rule is RULE_STATUS_LABEL and any(
                    label_start <= absolute_span[0]
                    and absolute_span[1] <= label_end
                    for label_start, label_end in reference_label_spans
                ):
                    continue
                if rule.name in matched_rules or any(
                    span[0] < previous_end and previous_start < span[1]
                    for previous_start, previous_end in matched_spans
                ):
                    continue
                matched_spans.append(span)
                matched_rules.add(rule.name)
                hits.append(TextHit(line_number, rule.name, original))
    return hits


def list_worktree_todo_paths(repository: Path) -> list[str]:
    result = run_git(
        repository,
        "ls-files",
        "-z",
        "--cached",
        "--others",
        "--exclude-standard",
        check=True,
    )
    return sorted(
        {
            path
            for path in result.stdout.split("\0")
            if path and path.rsplit("/", 1)[-1] == "TODO.md"
        }
    )


def read_index_entries(repository: Path) -> dict[str, list[tuple[str, str]]]:
    result = run_git(repository, "ls-files", "-s", "-z", check=True)
    entries: dict[str, list[tuple[str, str]]] = {}
    for record in result.stdout.split("\0"):
        if not record:
            continue
        metadata, path = record.split("\t", 1)
        mode, object_id, _stage = metadata.split(" ", 2)
        if path.rsplit("/", 1)[-1] == "TODO.md":
            entries.setdefault(path, []).append((mode, object_id))
    return entries


def read_index_blobs(
    repository: Path,
    object_ids: set[str],
) -> dict[str, bytes]:
    object_ids = sorted(object_ids)
    if not object_ids:
        return {}
    try:
        result = subprocess.run(
            ["git", "-C", str(repository), "cat-file", "--batch"],
            input=("\n".join(object_ids) + "\n").encode("ascii"),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        raise ValueError(f"无法运行 git cat-file：{error}") from error
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(detail or f"git cat-file 失败，退出码 {result.returncode}")
    return parse_index_blob_batch(result.stdout)


def parse_index_blob_batch(output: bytes) -> dict[str, bytes]:
    blobs: dict[str, bytes] = {}
    position = 0
    while position < len(output):
        header_end = output.find(b"\n", position)
        if header_end < 0:
            raise ValueError("无法解析 git cat-file --batch 的对象头")
        fields = output[position:header_end].split()
        position = header_end + 1
        if len(fields) == 2 and fields[1] == b"missing":
            object_id = fields[0].decode("ascii", errors="replace")
            raise ValueError(f"暂存区环境错误：找不到 blob 对象：{object_id}")
        if len(fields) != 3:
            raise ValueError("无法解析 git cat-file --batch 的对象头")
        try:
            object_id = fields[0].decode("ascii")
            object_type = fields[1]
            object_size = int(fields[2])
        except (UnicodeDecodeError, ValueError) as error:
            raise ValueError("无法解析 git cat-file --batch 的对象头") from error
        object_end = position + object_size
        if object_end >= len(output) or output[object_end : object_end + 1] != b"\n":
            raise ValueError("git cat-file --batch 返回的对象长度不完整")
        if object_type == b"blob":
            blobs[object_id] = output[position:object_end]
        position = object_end + 1
    return blobs


def scan_todo_bytes(path: str, content: bytes, staged: bool = False) -> list[TodoViolation]:
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError:
        return [
            TodoViolation(
                path,
                1,
                "UTF-8 编码",
                "无法按 UTF-8 解码 TODO.md",
                staged,
            )
        ]
    return [
        TodoViolation(path, hit.line_number, hit.rule, hit.original, staged)
        for hit in scan_todo_text(text)
    ]


def scan_worktree_todo_files(repository: Path) -> list[TodoViolation]:
    worktree_violations: list[TodoViolation] = []
    for path in list_worktree_todo_paths(repository):
        target = repository / path
        try:
            file_status = target.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(file_status.st_mode):
            continue
        try:
            content = target.read_bytes()
        except OSError as error:
            raise ValueError(f"无法读取 TODO.md：{path}：{error}") from error
        worktree_violations.extend(scan_todo_bytes(path, content))
    return worktree_violations


def scan_index_todo_files(
    index_entries: dict[str, list[tuple[str, str]]],
    index_blobs: dict[str, bytes],
    worktree_keys: set[tuple[str, int, str, str]],
) -> list[TodoViolation]:
    staged_violations: list[TodoViolation] = []
    for path, entries in index_entries.items():
        for mode, object_id in entries:
            if mode in NON_REGULAR_INDEX_MODES:
                continue
            content = index_blobs.get(object_id)
            if content is None:
                raise ValueError(
                    f"暂存区环境错误：缺少 blob 内容：{object_id}"
                )
            for violation in scan_todo_bytes(path, content, staged=True):
                key = (
                    violation.path,
                    violation.line_number,
                    violation.rule,
                    violation.original,
                )
                if key not in worktree_keys:
                    staged_violations.append(violation)
    return staged_violations


def check_todo_files(repository: Path) -> list[TodoViolation]:
    index_entries = read_index_entries(repository)
    index_object_ids = {
        object_id
        for entries in index_entries.values()
        for mode, object_id in entries
        if mode not in NON_REGULAR_INDEX_MODES
    }
    index_blobs = read_index_blobs(repository, index_object_ids)
    worktree_violations = scan_worktree_todo_files(repository)
    worktree_keys = {
        (violation.path, violation.line_number, violation.rule, violation.original)
        for violation in worktree_violations
    }
    staged_violations = scan_index_todo_files(index_entries, index_blobs, worktree_keys)
    violations = worktree_violations + staged_violations
    unique_violations = {
        (
            violation.path,
            violation.line_number,
            violation.rule,
            violation.original,
            violation.staged,
        ): violation
        for violation in violations
    }
    return sorted(
        unique_violations.values(),
        key=lambda violation: (
            violation.path,
            violation.line_number,
            violation.staged,
            violation.rule,
            violation.original,
        ),
    )


def display_text(value: str) -> str:
    escaped_backslashes = value.replace("\\", "\\\\")
    return "".join(
        character
        if character.isprintable()
        else character.encode("unicode_escape").decode("ascii")
        for character in escaped_backslashes
    )


def verify_checker_checkout() -> None:
    identity_result = run_git(
        REPOSITORY_ROOT,
        *CHECKER_IDENTITY_GIT_ARGUMENTS,
        check=False,
    )
    if identity_result.returncode != 0:
        detail = identity_result.stderr.strip() or "无法读取检查器所在检出身份"
        raise ValueError(detail)
    output = identity_result.stdout
    root_prefix = f"{REPOSITORY_ROOT}\n"
    if not output.startswith(root_prefix):
        raise ValueError("检查器上两级目录不是 git 检出根")
    common_path = output[len(root_prefix) :].removesuffix("\n")
    if not common_path:
        raise ValueError("无法读取检查器 git common-dir")
    common_directory = Path(common_path).resolve()
    if common_directory.parent.name != "xy-skills":
        raise ValueError(
            "git common-dir 的父目录名不是 xy-skills："
            f"{common_directory.parent.name}"
        )


class ChineseArgumentParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        print(
            f"参数错误：只接受必填参数 --repo；用法：{self.prog} --repo <仓根绝对路径>",
            file=sys.stderr,
        )
        raise SystemExit(2)


def main(argv: list[str] | None = None) -> int:
    parser = ChineseArgumentParser(
        add_help=False,
        allow_abbrev=False,
        usage="%(prog)s --repo <仓根绝对路径>",
        description="检查 TODO.md 中是否保留已完成状态。",
    )
    parser.add_argument("--repo", required=True, help="仓根绝对路径")
    arguments = parser.parse_args(argv)
    try:
        verify_checker_checkout()
    except (OSError, ValueError) as error:
        print(f"检查器不在 xy-skills 检出根里：{error}", file=sys.stderr)
        return 2

    try:
        repository = require_repository_root(arguments.repo)
        violations = check_todo_files(repository)
    except ArgumentError as error:
        print(f"参数错误：{error}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"检查失败：{error}", file=sys.stderr)
        return 2

    for violation in violations:
        rule = f"暂存版本的{violation.rule}" if violation.staged else violation.rule
        print(
            f"{display_text(violation.path)}:{violation.line_number}: "
            f"{rule}：{display_text(violation.original)}",
            file=sys.stderr,
        )
    if violations:
        print(
            "TODO 只记没做完的事：做完整条删除，部分做完只删做完的部分；"
            "业务状态恰好收住分句时，改说“TF32 关着”“母单关掉后”。",
            file=sys.stderr,
        )
    return 1 if violations else 0


if __name__ == "__main__":
    raise SystemExit(main())
