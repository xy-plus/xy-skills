"""检查工作树中的 TODO.md 状态标记。

读取已跟踪文件和未被忽略的新文件，是因为 TODO 要反映工作树当前给人看的内容。
检查器只挡明确标出完成或关闭的状态标记，不推断正文叙述是否已经做完。
业务状态恰好收住分句时也可能被挡，可改写成“关着”“关掉后”；没有标记的完成事项仍需靠规范和审查发现。
"""

import argparse
from dataclasses import dataclass
from pathlib import Path
import re
import stat
import sys


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care" / "xy-repo-map"))
from repo_map_lib.git_repository import (  # noqa: E402
    ArgumentError,
    require_repository_root,
    run_git,
)


STATUS_WORDS_W = (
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
MARK_WORDS_T = STATUS_WORDS_W + ("完成", "关闭", "解决", "收尾", "done")
W_PATTERN = "(?:" + "|".join(re.escape(word) for word in STATUS_WORDS_W) + ")"
T_WORDS = MARK_WORDS_T[:-1]
T_LABEL_PATTERN = "(?:" + "|".join(re.escape(word) for word in T_WORDS) + "|done)"
T_PATTERN = "(?:" + "|".join(re.escape(word) for word in T_WORDS) + "|(?<![A-Za-z0-9_])done(?![A-Za-z0-9_]))"
EMPHASIZED_T_PATTERN = (
    rf"(?:\*\*{T_LABEL_PATTERN}\*\*|__{T_LABEL_PATTERN}__|"
    rf"\*{T_LABEL_PATTERN}\*|_{T_LABEL_PATTERN}_)"
)
MARKER_WITH_EMPHASIS_PATTERN = rf"(?:{EMPHASIZED_T_PATTERN}|{T_PATTERN})"
CLAUSE_PUNCTUATION_PATTERN = r"(?:[，,。；;：:！!？?]|\.)"
SENTENCE_END_PATTERN = r"(?:[。；;！!？?]|\.)"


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


RULE_CHECKBOX = Rule(
    "复选框",
    re.compile(r"^[ \t]{0,3}(?:[-+*]|\d+[.)])[ \t]+\[[ xX]\](?:[ \t]|$)", re.MULTILINE),
    "复选框就是状态栏；TODO 条目不带状态，未勾的也不用。",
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
        rf"(?:{EMPHASIZED_T_PATTERN}|"
        rf"（\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*）|"
        rf"\(\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*\)|"
        rf"【\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*】|"
        rf"\[\s*{MARKER_WITH_EMPHASIS_PATTERN}\s*\](?![ \t]*(?:\(|:))|"
        rf"^[ \t]*(?:#{{1,6}}[ \t]+)?(?:(?:[-+*]|\d+[.)])[ \t]+)?"
        rf"{MARKER_WITH_EMPHASIS_PATTERN}[：:]|"
        rf"(?<=\|)[ \t]*{MARKER_WITH_EMPHASIS_PATTERN}[：:])",
        re.IGNORECASE | re.MULTILINE,
    ),
    "括号、条目开头或单独强调的标记是在给条目标状态。",
)
RULE_STATUS_CLAUSE = Rule(
    "状态词收住分句",
    re.compile(
        rf"(?:{W_PATTERN}|(?<![A-Za-z0-9_])done(?![A-Za-z0-9_]))"
        rf"(?=[ \t*_]*(?:{CLAUSE_PUNCTUATION_PATTERN}|\)|）|\||$))",
        re.IGNORECASE | re.MULTILINE,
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
        if text[position] != "\n":
            characters[position] = " "
            masked[position] = True


def _line_ranges(text: str):
    start = 0
    while start < len(text):
        newline = text.find("\n", start)
        end = len(text) if newline < 0 else newline
        content_end = end - 1 if end > start and text[end - 1] == "\r" else end
        yield start, end, content_end
        if newline < 0:
            return
        start = newline + 1


def _mask_fenced_code(text: str, characters: list[str], masked: list[bool]) -> None:
    marker = ""
    length = 0
    for start, end, content_end in _line_ranges(text):
        line = text[start:content_end]
        if not marker:
            opening = re.match(r"^ {0,3}(`{3,}|~{3,})", line)
            if opening:
                marker = opening.group(1)[0]
                length = len(opening.group(1))
                _blank_range(text, characters, masked, start, end)
            continue
        closing = re.match(r"^ {0,3}([`~]+)[ \t]*$", line)
        _blank_range(text, characters, masked, start, end)
        if closing and closing.group(1)[0] == marker and len(closing.group(1)) >= length:
            marker = ""
            length = 0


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
    while search < len(text) and text[search] != "\n":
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


def _mask_reference_targets(text: str, characters: list[str], masked: list[bool]) -> None:
    for start, end, content_end in _line_ranges(text):
        definition = re.match(r"^ {0,3}\[[^\]\n]+\]:", text[start:content_end])
        if definition and not any(masked[start : start + definition.end()]):
            _blank_range(text, characters, masked, start + definition.end(), end)


def _mask_autolinks(text: str, characters: list[str], masked: list[bool]) -> None:
    position = 0
    while position < len(text):
        if masked[position] or text[position] != "<":
            position += 1
            continue
        close = text.find(">", position + 1)
        if close < 0 or "\n" in text[position:close]:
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


def strip_markdown_skips(text: str) -> str:
    characters = list(text)
    masked = [False] * len(text)
    _mask_fenced_code(text, characters, masked)
    _mask_inline_code(text, characters, masked)
    _mask_link_targets(text, characters, masked)
    _mask_reference_targets(text, characters, masked)
    _mask_autolinks(text, characters, masked)
    _mask_bare_urls(text, characters, masked)
    return "".join(characters)


def scan_todo_text(text: str) -> list[TextHit]:
    searchable = strip_markdown_skips(text)
    original_lines = text.split("\n")
    searchable_lines = searchable.split("\n")
    hits: list[TextHit] = []
    for line_number, (original, line) in enumerate(
        zip(original_lines, searchable_lines), start=1
    ):
        if original.endswith("\r"):
            original = original[:-1]
            line = line[:-1]
        matched_spans: list[tuple[int, int]] = []
        matched_rules: set[str] = set()
        for rule in RULES:
            for match in rule.pattern.finditer(line):
                span = match.span()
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


def read_index_entries(repository: Path) -> dict[str, tuple[str, str]]:
    result = run_git(repository, "ls-files", "--stage", "-z", check=True)
    entries: dict[str, tuple[str, str]] = {}
    for record in result.stdout.split("\0"):
        if not record:
            continue
        metadata, path = record.split("\t", 1)
        mode, object_id, stage = metadata.split(" ", 2)
        if stage == "0":
            entries[path] = (mode, object_id)
    return entries


def differs_from_index(repository: Path, path: str, object_id: str) -> bool:
    result = run_git(
        repository,
        "hash-object",
        "--no-filters",
        "--",
        path,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "git hash-object 失败"
        raise ValueError(detail)
    return result.stdout.strip() != object_id


def check_todo_files(repository: Path) -> list[TodoViolation]:
    index_entries = read_index_entries(repository)
    violations: list[TodoViolation] = []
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
        try:
            text = content.decode("utf-8")
        except UnicodeDecodeError:
            violations.append(
                TodoViolation(path, 1, "UTF-8 编码", "无法按 UTF-8 解码 TODO.md")
            )
        else:
            violations.extend(
                TodoViolation(path, hit.line_number, hit.rule, hit.original)
                for hit in scan_todo_text(text)
            )
        indexed = index_entries.get(path)
        if indexed and differs_from_index(repository, path, indexed[1]):
            violations.append(
                TodoViolation(
                    path,
                    1,
                    "暂存版本与工作树不同",
                    "请先 git add 或还原 TODO.md",
                )
            )
    return sorted(
        violations,
        key=lambda violation: (
            violation.path,
            violation.line_number,
            violation.rule,
            violation.original,
        ),
    )


def display_text(value: str) -> str:
    return "".join(
        character
        if character.isprintable()
        else character.encode("unicode_escape").decode("ascii")
        for character in value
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
        repository = require_repository_root(arguments.repo)
        violations = check_todo_files(repository)
    except ArgumentError as error:
        print(f"参数错误：{error}", file=sys.stderr)
        return 2
    except (OSError, ValueError) as error:
        print(f"检查失败：{error}", file=sys.stderr)
        return 2

    for violation in violations:
        print(
            f"{display_text(violation.path)}:{violation.line_number}: "
            f"{violation.rule}：{display_text(violation.original)}",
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
