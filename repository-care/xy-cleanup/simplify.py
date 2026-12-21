"""Select, report and record automatic repository simplification work."""

import argparse
import ast
from dataclasses import dataclass
from datetime import timedelta
import difflib
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
REPOSITORY_CARE = Path(__file__).resolve().parents[1]
REPO_MAP_DIRECTORY = REPOSITORY_CARE / "xy-repo-map"
HANDOFF_CHECKER = REPOSITORY_ROOT / "xy-handoff" / "handoff_note_check"
SIMPLIFIED_PATH = "repo-map/simplified.json"
COMMIT_ID = re.compile(r"^[0-9a-f]{40}$")
FEATURE_ID = re.compile(r"^[a-z][a-z0-9-]*$")
AUTO_LINE_LIMIT = 4000
COOLDOWN = timedelta(days=7)
IDLE_AGE = timedelta(days=30)

sys.path.insert(0, str(REPOSITORY_ROOT))
sys.path.insert(0, str(REPOSITORY_CARE))
sys.path.insert(0, str(REPO_MAP_DIRECTORY))
sys.path.insert(0, str(HANDOFF_CHECKER))
from cli_errors import report_cli_argument_error, report_cli_input_error  # noqa: E402
from json_validation import object_without_duplicate_keys  # noqa: E402
from repo_map_lib.assign_files.ownership import assign_files  # noqa: E402
from repo_map_lib.git_repository import (  # noqa: E402
    ArgumentError,
    primary_checkout_name,
    primary_checkout_path,
    require_repository_root,
    run_git,
    tracked_paths,
)
from repo_map_lib.map_data import (  # noqa: E402
    _aggregate_feature_metrics,
    _count_sources,
    _load_inputs,
    _read_sources,
)
from repo_map_lib.registration_comparison import removed_registrations  # noqa: E402
from repo_map_lib.skip_paths.skip_paths import is_skipped_path  # noqa: E402
from repo_map_lib.validate_feature_list.features import (  # noqa: E402
    deepest_directory,
    load_features,
    load_features_at_commit,
)
from check_handoff import active_session_names  # noqa: E402


@dataclass
class RepositoryCounts:
    """A file-level count using the feature map's physical ownership rules."""

    root: Path
    features: dict
    order: list
    skip_paths: tuple
    owners: dict
    categories: dict
    counts: dict
    own: dict
    files: dict


@dataclass(frozen=True)
class SelectionContext:
    """Inputs shared by automatic candidate ordering and line selection."""

    repository: Path
    counts: RepositoryCounts
    head: str
    since: str
    records: dict
    now: float


def parser():
    result = argparse.ArgumentParser(description="自动精简功能并检查精简报告")
    commands = result.add_subparsers(dest="command", required=True)

    start = commands.add_parser("start", help="挑选功能并启动精简会话")
    start.add_argument("--repo", required=True, help="仓根的绝对路径")
    start_mode = start.add_mutually_exclusive_group(required=True)
    start_mode.add_argument("--since", help="本次合入前的主线提交")
    start_mode.add_argument(
        "--features", nargs="+", help="功能 id 列表，或单独写 全部"
    )

    report = commands.add_parser("report", help="校验精简说明并打印前后行数")
    report.add_argument("--repo", required=True, help="工作树的仓根绝对路径")
    report.add_argument("--base", required=True, help="精简前的合并基点")
    report.add_argument("--features", nargs="+", required=True, help="精简功能 id")
    report.add_argument("--notes", required=True, help="notes.json 路径")

    record = commands.add_parser("record", help="记录精简过的功能")
    record.add_argument("--repo", required=True, help="工作树的仓根绝对路径")
    record.add_argument("--features", nargs="+", required=True, help="精简功能 id")
    return result


def _git_text(repository, *arguments):
    result = run_git(repository, *arguments, check=False)
    if result.returncode:
        message = result.stderr.strip() or result.stdout.strip() or "git 命令失败"
        raise ValueError(message)
    return result.stdout


def _head(repository):
    return _git_text(repository, "rev-parse", "--verify", "HEAD^{commit}").strip()


def _is_ancestor(repository, ancestor, descendant):
    if COMMIT_ID.fullmatch(ancestor) is None:
        return False
    result = run_git(
        repository, "merge-base", "--is-ancestor", ancestor, descendant, check=False
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    raise ValueError(result.stderr.strip() or "无法比较 Git 提交")


def _load_counts(repository):
    root = require_repository_root(str(repository))
    paths, features, order, skip_paths, _missing_cycle_registry = _load_inputs(root)
    categories, sources = _read_sources(root, paths, skip_paths)
    counts = _count_sources(paths, categories, sources)
    owners = assign_files(features, order, paths)
    metrics = _aggregate_feature_metrics(features, order, paths, owners, counts)
    own_lines, _doc_chars, direct_files, _children, _totals, _total_doc_chars = metrics
    direct_files = {
        feature_id: [path for path in feature_files if not is_skipped_path(path, skip_paths)]
        for feature_id, feature_files in direct_files.items()
    }
    return RepositoryCounts(
        root,
        features,
        order,
        skip_paths,
        owners,
        categories,
        counts,
        own_lines,
        direct_files,
    )


def _line_total(line_counts):
    if hasattr(line_counts, "_asdict"):
        values = line_counts._asdict()
        return sum(values[name] for name in ("code", "docs", "comments", "tests"))
    return sum(line_counts.values())


def _read_simplified(repository, head):
    path = Path(repository) / SIMPLIFIED_PATH
    if not path.exists():
        return {}
    try:
        records = json.loads(
            path.read_text(encoding="utf-8"),
            object_pairs_hook=object_without_duplicate_keys,
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError(f"无法读取 {SIMPLIFIED_PATH}：{error}") from error
    if not isinstance(records, dict):
        raise ValueError(f"{SIMPLIFIED_PATH} 必须是对象")
    for feature_id, commit in records.items():
        if not isinstance(feature_id, str) or FEATURE_ID.fullmatch(feature_id) is None:
            raise ValueError(f"{SIMPLIFIED_PATH} 中有无效功能 id：{feature_id!r}")
        if not isinstance(commit, str) or COMMIT_ID.fullmatch(commit) is None:
            raise ValueError(
                f"精简记录 {feature_id} 必须是 40 位小写完整提交号"
            )
        try:
            is_ancestor = _is_ancestor(repository, commit, head)
        except ValueError:
            is_ancestor = False
        if not is_ancestor:
            raise ValueError(
                f"精简记录 {feature_id} 的提交不是 HEAD 的祖先：{commit}"
            )
    return records


def _commit_time(repository, commit):
    value = _git_text(repository, "show", "-s", "--format=%ct", commit).strip()
    try:
        return int(value)
    except ValueError as error:
        raise ValueError(f"无法读取提交时间：{commit}") from error


def _changed_paths(repository, old_commit, head):
    result = _git_text(
        repository, "diff", "--name-only", "-z", old_commit, head
    )
    return {
        path
        for path in result.split("\0")
        if path and not path.startswith("repo-map/")
    }


def _feature_paths_for_changes(counts, paths):
    assigned = {}
    for path in paths:
        if any(
            path == skipped or (skipped.endswith("/") and path.startswith(skipped))
            for skipped in counts.skip_paths
        ):
            continue
        feature_id = deepest_directory(path, counts.features, counts.order)
        assigned.setdefault(feature_id, set()).add(path)
    return assigned


def _last_file_change(repository, feature_paths):
    feature_paths = [path for path in feature_paths if not path.startswith("repo-map/")]
    if not feature_paths:
        return 0
    output = _git_text(
        repository, "log", "-1", "--format=%ct", "HEAD", "--", *sorted(feature_paths)
    ).strip()
    return int(output) if output else 0


def _file_change_times(repository, paths):
    if not paths:
        return {}
    output = _git_text(
        repository,
        "log",
        "--format=commit:%ct",
        "--name-only",
        "-z",
        "HEAD",
        "--",
        *sorted(paths),
    )
    current_time = None
    changed_at = {}
    for field in output.split("\0"):
        if not field:
            continue
        value = field.removeprefix("\n")
        if value.startswith("commit:"):
            current_time = int(value.removeprefix("commit:"))
        elif current_time is not None:
            changed_at.setdefault(value, current_time)
    return changed_at


def _candidate_features(context):
    repository = context.repository
    counts = context.counts
    head = context.head
    since = context.since
    records = context.records
    now = context.now
    changed_now = _feature_paths_for_changes(
        counts, _changed_paths(repository, since, head)
    )
    last_changes = {}
    changed_since_record = {}
    changes_by_commit = {}
    for feature_id, commit in records.items():
        if commit not in changes_by_commit:
            changes_by_commit[commit] = _feature_paths_for_changes(
                counts, _changed_paths(repository, commit, head)
            )
        changed_since_record[feature_id] = changes_by_commit[commit].get(
            feature_id, set()
        )
        last_changes[feature_id] = _commit_time(repository, commit)

    picked_recent = {
        feature_id
        for feature_id, committed in last_changes.items()
        if now - committed < COOLDOWN.total_seconds()
    }
    first = [
        feature_id
        for feature_id in counts.order
        if feature_id not in picked_recent and changed_now.get(feature_id)
    ]
    second = [
        feature_id
        for feature_id in counts.order
        if feature_id not in picked_recent
        and feature_id not in first
        and changed_since_record.get(feature_id)
        and not changed_now.get(feature_id)
    ]

    idle_before = now - IDLE_AGE.total_seconds()
    third = []
    oldest_activity = {}
    for feature_id in counts.order:
        if feature_id in picked_recent or feature_id in first or feature_id in second:
            continue
        feature_paths = counts.files[feature_id]
        last_file = _last_file_change(repository, feature_paths)
        last_simplified = last_changes.get(feature_id, 0)
        last_activity = max(last_file, last_simplified)
        oldest_activity[feature_id] = last_activity
        if last_file <= idle_before and last_simplified <= idle_before:
            third.append(feature_id)
    third.sort(key=lambda feature_id: (oldest_activity[feature_id], counts.order.index(feature_id)))
    return [
        (feature_id, "这次改到", changed_now[feature_id]) for feature_id in first
    ] + [
        (feature_id, "上次精简后有改动", changed_since_record[feature_id])
        for feature_id in second
    ] + [
        (feature_id, "30 天没人管", set(counts.files[feature_id]))
        for feature_id in third
    ]


def _manual_candidates(counts, features, records, now):
    if features == ["全部"]:
        selected = [
            feature_id
            for feature_id in counts.order
            if feature_id not in records
            or now - _commit_time(counts.root, records[feature_id])
            >= COOLDOWN.total_seconds()
        ]
        return [(feature_id, "全部", set(counts.files[feature_id])) for feature_id in selected]
    if len(features) != len(set(features)):
        raise ArgumentError("--features 不能重复列出功能 id")
    unknown = [feature_id for feature_id in features if feature_id not in counts.features]
    if unknown:
        raise ArgumentError("--features 中有未知功能 id：" + ", ".join(unknown))
    requested = set(features)
    return [
        (feature_id, "点名", set(counts.files[feature_id]))
        for feature_id in counts.order
        if feature_id in requested
    ]


def _select_partial_files(
    counts, feature_id, candidate_paths, remaining, allow_oversized_single_file
):
    all_paths = list(counts.files[feature_id])
    total = _line_total(counts.own[feature_id])
    if total <= remaining:
        return all_paths, total, remaining - total

    candidate_set = set(candidate_paths)
    ordered_paths = [path for path in all_paths if path in candidate_set]
    if not ordered_paths:
        return [], 0, remaining
    if isinstance(candidate_paths, set):
        ordered_paths.sort()
    else:
        ordered_paths = [path for path in candidate_paths if path in candidate_set]
    selected = []
    used = 0
    for path in ordered_paths:
        size = _line_total(counts.counts[path])
        if size <= remaining - used:
            selected.append(path)
            used += size
        elif (
            size > AUTO_LINE_LIMIT
            and allow_oversized_single_file
            and not selected
            and used == 0
        ):
            selected.append(path)
            used += size
            return selected, used, 0
    return selected, used, remaining - used


def _automatic_selection(context):
    candidates = _candidate_features(context)
    selected = []
    remaining = AUTO_LINE_LIMIT
    for feature_id, reason, candidate_paths in candidates:
        if (
            reason == "30 天没人管"
            and _line_total(context.counts.own[feature_id]) > remaining
        ):
            file_times = _file_change_times(context.repository, candidate_paths)
            candidate_paths = sorted(
                candidate_paths,
                key=lambda path: (file_times.get(path, 0), path),
            )
        has_selected_files = any(paths for _picked_id, _picked_reason, paths in selected)
        paths, _selected_lines, next_remaining = _select_partial_files(
            context.counts,
            feature_id,
            candidate_paths,
            remaining,
            allow_oversized_single_file=not has_selected_files,
        )
        if not paths and _line_total(context.counts.own[feature_id]) != 0:
            continue
        selected.append((feature_id, reason, paths))
        remaining = next_remaining
        if remaining <= 0:
            break
    return selected


def _prompt(repository, feature_rows, mode, batches=None):
    lines = [
        "请按 repository-care/xy-cleanup/SKILL.md 的精简要求完成这次工作。",
        f"仓根：{repository}",
        f"触发方式：{mode}",
        "只精简下面列出的功能；没有列出文件时处理该功能的全部直属文件。",
    ]
    if batches is None:
        for feature_id, _reason, paths in feature_rows:
            lines.append(f"功能：{feature_id}")
            if paths:
                lines.append("只处理这些直属文件：" + ", ".join(paths))
    else:
        for batch_number, batch in enumerate(batches, 1):
            lines.append(f"第 {batch_number} 批：")
            for feature_id, _reason, paths in batch:
                lines.append(f"功能：{feature_id}")
                if paths:
                    lines.append("本批只处理这些直属文件：" + ", ".join(paths))
    lines.append(
        "按 xy-workflow 快速任务流程在隔离工作树完成、单独审查和合入，"
        "通过全套测试后运行 simplify.py report 与 record；不要自行重新挑功能。"
    )
    return "\n".join(lines)


def _manual_batches(counts, picked):
    """Group manual work into four-thousand-line batches, splitting large features."""
    batches = []
    current = []
    current_lines = 0

    def finish_batch():
        nonlocal current, current_lines
        if current:
            batches.append(current)
            current = []
            current_lines = 0

    for feature_id, reason, _candidate_paths in picked:
        total = _line_total(counts.own[feature_id])
        if total <= AUTO_LINE_LIMIT:
            if current_lines + total > AUTO_LINE_LIMIT:
                finish_batch()
            current.append((feature_id, reason, None))
            current_lines += total
            continue
        finish_batch()
        file_group = []
        group_lines = 0
        for path in counts.files[feature_id]:
            size = _line_total(counts.counts[path])
            if file_group and group_lines + size > AUTO_LINE_LIMIT:
                batches.append([(feature_id, reason, file_group)])
                file_group = []
                group_lines = 0
            file_group.append(path)
            group_lines += size
            if size > AUTO_LINE_LIMIT:
                batches.append([(feature_id, reason, file_group)])
                file_group = []
                group_lines = 0
        if file_group:
            batches.append([(feature_id, reason, file_group)])
    finish_batch()
    return batches


def _select_start_features(context, features):
    if context.since is not None:
        return _automatic_selection(context), f"自动（since {context.since}）"
    if not features or ("全部" in features and features != ["全部"]):
        raise ArgumentError("--features 使用 全部 时不能再列功能 id")
    return (
        _manual_candidates(context.counts, features, context.records, context.now),
        "手动",
    )


def _print_selected_features(counts, picked):
    prompt_rows = []
    for feature_id, reason, paths in picked:
        lines = sum(_line_total(counts.counts[path]) for path in paths)
        partial = len(paths) < len(counts.files[feature_id])
        if partial:
            print(f"{feature_id}\t{lines}\t{reason}\t部分文件：{', '.join(paths)}")
            prompt_rows.append((feature_id, reason, paths))
        else:
            print(f"{feature_id}\t{lines}\t{reason}")
            prompt_rows.append((feature_id, reason, None))
    return prompt_rows


def _launch_start(root, counts, picked, mode, since):
    if not picked:
        print("没有到期功能；不启动精简会话")
        return 0
    name = f"精简 {primary_checkout_name(root)}"
    try:
        names = active_session_names()
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"无法检查现有会话：{error}") from error
    if name in names:
        print(f"会话名字已存在：{name}；不启动精简会话")
        return 0

    prompt_rows = _print_selected_features(counts, picked)
    batch_rows = _manual_batches(counts, picked) if since is None else None
    if since is None:
        print(f"共 {len(batch_rows)} 批；每批分别审查、合入，全部完成后统一记录和汇报。")
    result = subprocess.run(
        ["claude", "--bg", "-n", name, _prompt(root, prompt_rows, mode, batch_rows)],
        cwd=primary_checkout_path(root),
        check=False,
    )
    return 1 if result.returncode else 0


def start(repository, *, since=None, features=None, now=None):
    root = require_repository_root(repository)
    if (since is None) == (features is None):
        raise ArgumentError("--since 与 --features 必须且只能提供一个")
    head = _head(root)
    if since is not None:
        try:
            valid_since = _is_ancestor(root, since, head)
        except ValueError:
            valid_since = False
        if not valid_since:
            raise ArgumentError("--since 必须是 HEAD 的祖先提交")
    feature_directory = root / "repo-map" / "features"
    if not feature_directory.is_dir() or not any(feature_directory.glob("*.json")):
        print("没有功能图；不启动精简会话")
        return 0
    counts = _load_counts(root)
    now = time.time() if now is None else now
    records = _read_simplified(root, head)
    context = SelectionContext(root, counts, head, since, records, now)
    picked, mode = _select_start_features(context, features)
    return _launch_start(root, counts, picked, mode, since)


def _read_json(path, label):
    try:
        return json.loads(
            Path(path).read_text(encoding="utf-8"),
            object_pairs_hook=object_without_duplicate_keys,
        )
    except (OSError, UnicodeError, ValueError) as error:
        raise ValueError(f"无法读取 {label}：{error}") from error


def _note_entry_errors(label, entry, keys):
    if not isinstance(entry, dict):
        return [f"{label} 必须是对象"], None
    errors = []
    errors.extend(f"{label} 缺少字段 {key}" for key in sorted(keys - entry.keys()))
    errors.extend(f"{label} 有多余字段 {key}" for key in sorted(entry.keys() - keys))
    if keys - entry.keys() or entry.keys() - keys:
        return errors, None
    values_valid = True
    for key in keys:
        value = entry[key]
        if not isinstance(value, str) or (key != "after" and not value.strip()):
            errors.append(f"{label}.{key} 必须是非空字符串")
            values_valid = False
    if not values_valid:
        return errors, None
    return errors, tuple(entry[key] for key in sorted(keys))


def _notes_field_errors(field, entries, keys):
    if not isinstance(entries, list):
        return [f"notes.{field} 必须是数组"]
    errors = []
    seen = set()
    for index, entry in enumerate(entries):
        entry_errors, identity = _note_entry_errors(
            f"notes.{field}[{index}]", entry, keys
        )
        errors.extend(entry_errors)
        if identity is not None:
            if field == "tests_removed":
                identity = entry["test"]
            if identity in seen:
                errors.append(f"notes.{field}[{index}] 与前一项重复")
            seen.add(identity)
    return errors


def _notes_errors(notes):
    expected = {"removed", "tests_removed", "rewritten", "not_reduced"}
    schemas = {
        "removed": {"what", "usage_trace", "reverse_search"},
        "tests_removed": {"test", "why"},
        "rewritten": {"file", "before", "after"},
        "not_reduced": {"feature", "why"},
    }
    if not isinstance(notes, dict):
        return ["notes 必须是对象"]
    errors = [
        *(f"notes 缺少字段 {key}" for key in sorted(expected - notes.keys())),
        *(f"notes 有多余字段 {key}" for key in sorted(notes.keys() - expected)),
    ]
    if errors:
        return errors
    for field, keys in schemas.items():
        errors.extend(_notes_field_errors(field, notes[field], keys))
    return errors


def _snapshot(repository, commit=None):
    if commit is None:
        features, order, errors = load_features(repository, tracked_paths(repository))
        if errors:
            raise ValueError("\n".join(errors))
        if not order:
            raise ValueError("HEAD 中没有功能图")
        return {"root": order[0], "features": features, "order": order}
    document = load_features_at_commit(repository, commit)
    if not isinstance(document, dict):
        raise ValueError("功能图根记录无效")
    features = {}
    order = []

    def visit(value, parent=None):
        feature_id = value.get("id") if isinstance(value, dict) else None
        if not isinstance(feature_id, str) or feature_id in features:
            raise ValueError(f"功能图有无效或重复功能 id：{feature_id!r}")
        item = dict(value)
        item["parent"] = parent
        features[feature_id] = item
        order.append(feature_id)
        children = item.get("children", [])
        if not isinstance(children, list):
            raise ValueError(f"功能 {feature_id} 的 children 无效")
        for child in children:
            visit(child, feature_id)

    visit(document)
    return {"root": document["id"], "features": features, "order": order}


def _run_test_case_names(source, path):
    if path.endswith(".py"):
        try:
            tree = ast.parse(source)
        except SyntaxError:
            return set()
        found = set()

        def visit(node, class_parts=()):
            for child in getattr(node, "body", ()):
                if isinstance(child, ast.ClassDef):
                    visit(child, (*class_parts, child.name))
                elif isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) and child.name.startswith("test"):
                    name = ".".join((*class_parts, child.name))
                    found.add(name)

        visit(tree)
        return found
    if path.endswith(".rs"):
        return set(
            re.findall(
                r"#\s*\[\s*test\s*\]\s*(?:#\s*\[[^\]]+\]\s*)*"
                r"(?:pub(?:\([^)]*\))?\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)",
                source,
            )
        )
    return set()


def _committed_text(repository, commit, path):
    result = run_git(repository, "show", f"{commit}:{path}", check=False)
    if result.returncode:
        return None
    return result.stdout


def _changed_file_pairs(repository, base, head):
    fields = _git_text(
        repository, "diff", "--name-status", "-z", "-M", base, head
    ).split("\0")
    pairs = []
    index = 0
    while index < len(fields):
        status = fields[index]
        index += 1
        if not status:
            continue
        if status.startswith(("R", "C")):
            if index + 1 >= len(fields):
                raise ValueError("Git 改名差异缺少旧路径或新路径")
            pairs.append((fields[index], fields[index + 1]))
            index += 2
        elif index < len(fields):
            path = fields[index]
            index += 1
            if status.startswith("A"):
                pairs.append((None, path))
            elif status.startswith("D"):
                pairs.append((path, None))
            else:
                pairs.append((path, path))
    return pairs


def _removed_tests(repository, base, head):
    removed = []
    for before_path, after_path in _changed_file_pairs(repository, base, head):
        if before_path is None or not before_path.endswith((".py", ".rs")):
            continue
        before = _committed_text(repository, base, before_path)
        after = _committed_text(repository, head, after_path) if after_path else None
        if before is None:
            continue
        old_names = _run_test_case_names(before, before_path)
        new_names = _run_test_case_names(after or "", after_path or before_path)
        removed.extend(
            f"{before_path}::{name}" for name in sorted(old_names - new_names)
        )
    return removed


def _count_report_state(repository):
    counts = _load_counts(repository)
    return counts


def _worktree_at(repository, commit, parent):
    path = parent / "baseline"
    result = run_git(
        repository, "worktree", "add", "--quiet", "--detach", str(path), commit,
        check=False,
    )
    if result.returncode:
        raise ValueError(result.stderr.strip() or result.stdout.strip() or "无法建立基点工作树")
    return path


def _read_path_text(repository, path):
    source_path = Path(repository) / path
    if source_path.is_symlink() or not source_path.is_file():
        return None
    try:
        content = source_path.read_bytes()
    except OSError as error:
        raise ValueError(f"无法读取 {path}：{error}") from error
    if b"\0" in content:
        return None
    return content.decode("utf-8", errors="replace")


def _changed_nonempty_markdown_lines(before, after):
    old_lines = before.splitlines()
    new_lines = after.splitlines()
    changed = []
    matcher = difflib.SequenceMatcher(a=old_lines, b=new_lines, autojunk=False)
    for tag, start, end, _new_start, _new_end in matcher.get_opcodes():
        if tag != "equal":
            changed.extend(line for line in old_lines[start:end] if line.strip())
    return changed


def _selected_markdown_paths(counts, selected):
    return {
        path
        for path, feature_id in counts.owners.items()
        if feature_id in selected and counts.categories.get(path) == "docs"
    }


def _markdown_notes_by_file(notes):
    entries_by_file = {}
    for entry in notes["rewritten"]:
        entries_by_file.setdefault(entry["file"], []).append(entry)
    return entries_by_file


def _markdown_entry_errors(entries_by_file, before_counts, after_counts, base_markdown, head_markdown):
    errors = []
    for path, entries in entries_by_file.items():
        if path not in base_markdown | head_markdown:
            errors.append(f"rewritten.file 不属于所选功能的直属 Markdown 文件：{path}")
            continue
        before_text = _read_path_text(before_counts.root, path) if path in base_markdown else None
        after_text = _read_path_text(after_counts.root, path) if path in head_markdown else None
        for entry in entries:
            if before_text is None or entry["before"] not in before_text:
                errors.append(f"rewritten.before 不是基点版 {path} 的原文")
            if entry["after"] and (after_text is None or entry["after"] not in after_text):
                errors.append(f"rewritten.after 不是 HEAD 版 {path} 的原文")
            elif not entry["after"] and after_text is not None:
                errors.append(f"rewritten.after 为空但 HEAD 中仍有文件：{path}")
    return errors


def _markdown_changed_line_errors(entries_by_file, before_counts, after_counts, base_markdown, head_markdown):
    errors = []
    for path in sorted(base_markdown | head_markdown):
        before_text = _read_path_text(before_counts.root, path) if path in base_markdown else ""
        after_text = _read_path_text(after_counts.root, path) if path in head_markdown else ""
        if before_text is None:
            before_text = ""
        if after_text is None:
            after_text = ""
        missing_lines = _changed_nonempty_markdown_lines(before_text, after_text)
        acknowledged = {
            line
            for entry in entries_by_file.get(path, [])
            for line in entry["before"].splitlines()
        }
        for line in dict.fromkeys(missing_lines):
            if line not in acknowledged:
                errors.append(f"Markdown 改动未写入 rewritten.before：{path}: {line}")
    return errors


def _rewritten_markdown_errors(notes, before_counts, after_counts, selected):
    base_markdown = _selected_markdown_paths(before_counts, selected)
    head_markdown = _selected_markdown_paths(after_counts, selected)
    entries_by_file = _markdown_notes_by_file(notes)
    errors = _markdown_entry_errors(
        entries_by_file, before_counts, after_counts, base_markdown, head_markdown
    )
    errors.extend(
        _markdown_changed_line_errors(
            entries_by_file, before_counts, after_counts, base_markdown, head_markdown
        )
    )
    return errors


def _selected_feature_ids(features, before_snapshot, after_snapshot):
    unknown = [
        feature_id
        for feature_id in features
        if feature_id not in before_snapshot["features"]
        and feature_id not in after_snapshot["features"]
    ]
    if unknown:
        raise ValueError("--features 中的功能不在基点或 HEAD 图上：" + ", ".join(unknown))
    if len(features) != len(set(features)):
        raise ArgumentError("--features 不能重复列出功能 id")
    return set(features)


def _notes_identity_set(notes, field, key):
    return {entry[key] for entry in notes[field]}


def _report_output(before_counts, after_counts, selected, notes, root_unregistered):
    output = ["精简报告校验通过", "", "功能行数（代码／测试／文档／注释）："]
    ordered_ids = [
        *before_counts.order,
        *(feature_id for feature_id in after_counts.order if feature_id not in before_counts.features),
    ]
    for feature_id in ordered_ids:
        if feature_id not in selected:
            continue
        before = before_counts.own.get(feature_id, {name: 0 for name in ("code", "tests", "docs", "comments")})
        after = after_counts.own.get(feature_id, {name: 0 for name in ("code", "tests", "docs", "comments")})
        names = ("code", "tests", "docs", "comments")
        left = "/".join(str(before[name]) for name in names)
        right = "/".join(str(after[name]) for name in names)
        output.append(f"- {feature_id}：{left} → {right}（合计 {_line_total(before)} → {_line_total(after)}）")
    before_total = sum(_line_total(counts) for counts in before_counts.own.values())
    after_total = sum(_line_total(counts) for counts in after_counts.own.values())
    output.extend(("", f"全仓：{before_total} → {after_total} 行", "", "删除内容："))
    if root_unregistered and not notes["removed"]:
        output.append("根功能没登记 used_by_repositories，这次没删没人用的东西")
    output.extend(
        f"- {item['what']}：使用来源追查 {item['usage_trace']}；反向检索 {item['reverse_search']}"
        for item in notes["removed"]
    )
    output.append("删掉的测试：")
    output.extend(f"- {item['test']}：{item['why']}" for item in notes["tests_removed"])
    output.append("Markdown 对照：")
    output.extend(f"- {item['file']}：{item['before']} → {item['after']}" for item in notes["rewritten"])
    output.append("未减到一半：")
    output.extend(f"- {item['feature']}：{item['why']}" for item in notes["not_reduced"])
    return "\n".join(output)


def _removed_registration_errors(base_snapshot, head_snapshot, notes):
    removed_features, removed_items = removed_registrations(
        base_snapshot["features"], head_snapshot["features"]
    )
    required = set(removed_features) | {
        f"{feature_id}:{item_id}" for feature_id, item_id in removed_items
    }
    documented = _notes_identity_set(notes, "removed", "what")
    return [f"功能图删减未说明：{removed}" for removed in sorted(required - documented)]


def _removed_test_errors(repository, base, head, notes):
    documented = _notes_identity_set(notes, "tests_removed", "test")
    actual = set(_removed_tests(repository, base, head))
    errors = [
        f"删掉的测试未说明：{test_name}"
        for test_name in sorted(actual)
        if test_name not in documented
    ]
    errors.extend(
        f"notes.tests_removed 多列了未删除的测试：{test_name}"
        for test_name in sorted(documented - actual)
    )
    return errors


def _not_reduced_errors(before_counts, after_counts, selected, notes):
    documented = _notes_identity_set(notes, "not_reduced", "feature")
    errors = []
    for feature_id in selected:
        before = before_counts.own.get(
            feature_id, {name: 0 for name in ("code", "tests", "docs", "comments")}
        )
        after = after_counts.own.get(
            feature_id, {name: 0 for name in ("code", "tests", "docs", "comments")}
        )
        if _line_total(after) > _line_total(before) / 2 and feature_id not in documented:
            errors.append(f"功能 {feature_id} 减量不到一半，缺少 not_reduced 说明")
    return errors


def _unregistered_removal_errors(base_snapshot, notes):
    root_feature = base_snapshot["features"][base_snapshot["root"]]
    if "used_by_repositories" not in root_feature and notes["removed"]:
        return ["根功能未登记 used_by_repositories 时 removed 必须为空"]
    return []


def report(repository, base, features, notes_path):
    root = require_repository_root(repository)
    head = _head(root)
    if not _is_ancestor(root, base, head):
        raise ArgumentError("--base 必须是 HEAD 的祖先提交")
    if len(features) != len(set(features)):
        raise ArgumentError("--features 不能重复列出功能 id")
    notes = _read_json(notes_path, "notes.json")
    errors = _notes_errors(notes)
    if errors:
        print("\n".join(errors))
        return 1

    base_snapshot = _snapshot(root, base)
    head_snapshot = _snapshot(root)
    selected = _selected_feature_ids(features, base_snapshot, head_snapshot)
    errors.extend(_removed_registration_errors(base_snapshot, head_snapshot, notes))
    errors.extend(_removed_test_errors(root, base, head, notes))

    current_root = _count_report_state(root)
    temp_root = Path(tempfile.mkdtemp(prefix="xy-simplify-report-"))
    baseline_root = None
    try:
        baseline_root = _worktree_at(root, base, temp_root)
        before_counts = _count_report_state(baseline_root)
        after_counts = current_root
        errors.extend(_not_reduced_errors(before_counts, after_counts, selected, notes))
        errors.extend(_rewritten_markdown_errors(notes, before_counts, after_counts, selected))
        errors.extend(_unregistered_removal_errors(base_snapshot, notes))
    finally:
        if baseline_root is not None:
            run_git(root, "worktree", "remove", "--force", str(baseline_root), check=False)
        shutil.rmtree(temp_root, ignore_errors=True)
    if errors:
        print("\n".join(dict.fromkeys(errors)))
        return 1
    base_root = base_snapshot["features"][base_snapshot["root"]]
    root_unregistered = "used_by_repositories" not in base_root
    print(_report_output(before_counts, after_counts, selected, notes, root_unregistered))
    return 0


def record(repository, features):
    root = require_repository_root(repository)
    head = _head(root)
    paths = tracked_paths(root)
    values, order, errors = load_features(root, paths)
    if errors:
        raise ValueError("\n".join(errors))
    if len(features) != len(set(features)):
        raise ArgumentError("--features 不能重复列出功能 id")
    unknown = [feature_id for feature_id in features if feature_id not in values]
    if unknown:
        raise ValueError("要记录的功能不在图上：" + ", ".join(unknown))
    existing = _read_simplified(root, head)
    records = {feature_id: existing[feature_id] for feature_id in existing if feature_id in values}
    for feature_id in features:
        records[feature_id] = head
    path = root / SIMPLIFIED_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(records, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"已记录 {len(features)} 个功能：{SIMPLIFIED_PATH}（{head}）")
    return 0


def main(argv=None):
    options = parser().parse_args(sys.argv[1:] if argv is None else argv)
    try:
        if options.command == "start":
            return start(
                options.repo,
                since=options.since,
                features=options.features,
            )
        if options.command == "report":
            return report(options.repo, options.base, options.features, options.notes)
        return record(options.repo, options.features)
    except ArgumentError as error:
        return report_cli_argument_error(error)
    except (OSError, UnicodeError, ValueError, subprocess.SubprocessError) as error:
        return report_cli_input_error(error)


if __name__ == "__main__":
    sys.exit(main())
