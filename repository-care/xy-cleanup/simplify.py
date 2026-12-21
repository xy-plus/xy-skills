"""Select, report and record automatic repository simplification work."""

import argparse
from dataclasses import dataclass
from datetime import timedelta
import json
from pathlib import Path
import re
import subprocess
import sys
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
from repo_map_lib.skip_paths.skip_paths import is_skipped_path  # noqa: E402
from repo_map_lib.validate_feature_list.features import (  # noqa: E402
    deepest_directory,
    load_features,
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


def report(repository, base, features, notes_path):
    sys.modules.setdefault("simplify", sys.modules[__name__])
    from simplify_report import report as validate_report

    return validate_report(repository, base, features, notes_path)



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
