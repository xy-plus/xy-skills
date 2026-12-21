"""Validate simplification notes and print before-and-after line counts."""

import ast
from collections import Counter
import difflib
import json
from pathlib import Path
import re
import shutil
import tempfile

from json_validation import object_without_duplicate_keys
from repo_map_lib.git_repository import (
    ArgumentError,
    require_repository_root,
    run_git,
    tracked_paths,
)
from repo_map_lib.registration_comparison import removed_registrations
from repo_map_lib.validate_feature_list.features import load_features, load_features_at_commit
from simplify import (
    _git_text,
    _head,
    _is_ancestor,
    _line_total,
    _load_counts,
)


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
        deleted_lines = Counter(
            line.strip()
            for line in _changed_nonempty_markdown_lines(before_text or "", after_text or "")
        )
        for entry in entries:
            if before_text is None or entry["before"] not in before_text:
                errors.append(f"rewritten.before 不是基点版 {path} 的原文")
            if entry["after"]:
                if after_text is None or entry["after"] not in after_text:
                    errors.append(f"rewritten.after 不是 HEAD 版 {path} 的原文")
            else:
                before_lines = Counter(
                    line.strip()
                    for line in entry["before"].splitlines()
                    if line.strip()
                )
                for line, count in before_lines.items():
                    if deleted_lines[line] < count:
                        errors.append(
                            f"rewritten.after 为空但这段在 HEAD 版 {path} 里还留着：{line}"
                        )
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


