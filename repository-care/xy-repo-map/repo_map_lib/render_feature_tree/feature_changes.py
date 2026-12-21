"""Compare registered feature wording with a committed feature map."""

import json

from ..git_repository import ArgumentError, run_git, tracked_paths
from ..registration_comparison import item_texts, why_text
from ..skip_paths.skip_paths import read_skip_paths
from ..validate_feature_list.features import (
    feature_map_exists_at_commit,
    load_features,
    load_features_at_commit,
)


ROOT_COLLECTIONS = (
    ("subrepositories", "子仓", True),
    ("external_dependencies", "外部依赖", False),
    ("existing_cycle_imports", "已有成环引用", False),
    ("used_by_repositories", "使用本仓的其他仓", False),
)


def resolve_commit(repository, requested):
    result = run_git(
        repository,
        "rev-parse",
        "--verify",
        f"{requested}^{{commit}}",
        check=False,
    )
    if result.returncode:
        raise ArgumentError(f"--since 不是可解析的提交：{requested}")
    return result.stdout.strip()


def _child_ids(feature):
    children = feature.get("children", [])
    if not isinstance(children, list):
        return []
    return [
        child.get("id") if isinstance(child, dict) else child
        for child in children
    ]


def _snapshot(document):
    features = {}
    order = []

    def visit(value, parent):
        if not isinstance(value, dict) or not isinstance(value.get("id"), str):
            return
        feature_id = value["id"]
        features[feature_id] = {**value, "parent": parent}
        order.append(feature_id)
        for child in value.get("children", []):
            visit(child, feature_id)

    visit(document, None)
    return {"root": document.get("id"), "features": features, "order": order}


def _current_snapshot(repository):
    paths = tracked_paths(repository)
    features, order, errors = load_features(repository, paths)
    if errors:
        raise ValueError("\n".join(errors))
    skip = set(read_skip_paths(repository, paths))
    return {"root": order[0], "features": features, "order": order}, skip


def _skip_at_commit(repository, commit):
    result = run_git(repository, "show", f"{commit}:repo-map/skip.json", check=False)
    if result.returncode:
        return set()
    try:
        values = json.loads(result.stdout)
    except (UnicodeError, ValueError) as error:
        raise ValueError(f"{commit} 中的 repo-map/skip.json 不是合法 JSON：{error}") from error
    if not isinstance(values, list) or any(not isinstance(value, str) for value in values):
        raise ValueError(f"{commit} 中的 repo-map/skip.json 必须是字符串数组")
    return set(values)


def _format_text(value):
    return f"「{value}」"


def _feature_name(snapshot, feature_id):
    feature = snapshot["features"].get(feature_id, {})
    title = feature.get("title", feature_id)
    return f"{title}（{feature_id}）"


def _parent_label(snapshot, feature_id):
    parent = snapshot["features"][feature_id].get("parent")
    return "根功能" if parent is None else _feature_name(snapshot, parent)


def _item_changes(old_items, current_items):
    old = item_texts(old_items)
    current = item_texts(current_items)
    if not isinstance(old, list) or not isinstance(current, list):
        return []
    old_by_id = dict(old)
    current_by_id = dict(current)
    changes = []
    for item_id, old_text in old:
        if item_id not in current_by_id:
            changes.append(f"删除条目 {item_id}：{_format_text(old_text)}")
        elif old_text != current_by_id[item_id]:
            changes.append(
                f"改写条目 {item_id}：{_format_text(old_text)} → "
                f"{_format_text(current_by_id[item_id])}"
            )
    for item_id, current_text in current:
        if item_id not in old_by_id:
            changes.append(f"新增条目 {item_id}：{_format_text(current_text)}")
    old_order = [item_id for item_id, _text in old if item_id in current_by_id]
    current_order = [item_id for item_id, _text in current if item_id in old_by_id]
    if old_order != current_order:
        changes.append(
            "条目顺序："
            + "、".join(old_order)
            + " → "
            + "、".join(current_order)
        )
    return changes


def _collection_items(value, key):
    values = value.get(key)
    if values is None:
        return None
    if key == "existing_cycle_imports" and isinstance(values, list):
        return sorted(
            f"{item.get('from')} → {item.get('to')}"
            for item in values
            if isinstance(item, dict)
        )
    if isinstance(values, list):
        return [str(item) for item in values]
    return [str(values)]


def _root_collection_changes(old, current):
    changes = []
    for key, label, ordered in ROOT_COLLECTIONS:
        old_values = _collection_items(old, key)
        new_values = _collection_items(current, key)
        if old_values == new_values:
            continue
        if old_values is None or new_values is None:
            changes.append(
                f"{label}登记：{old_values if old_values is not None else '未登记'} → "
                f"{new_values if new_values is not None else '未登记'}"
            )
            continue
        old_set, new_set = set(old_values), set(new_values)
        added = sorted(new_set - old_set)
        removed = sorted(old_set - new_set)
        if added:
            changes.append(f"新增{label}：{'、'.join(added)}")
        if removed:
            changes.append(f"删除{label}：{'、'.join(removed)}")
        if ordered:
            common = old_set & new_set
            old_common_order = [value for value in old_values if value in common]
            new_common_order = [value for value in new_values if value in common]
            if old_common_order != new_common_order:
                changes.append(
                    f"{label}顺序：{'、'.join(old_common_order)} → "
                    f"{'、'.join(new_common_order)}"
                )
    return changes


def _feature_changes(old_snapshot, current_snapshot, feature_id):
    old = old_snapshot["features"][feature_id]
    current = current_snapshot["features"][feature_id]
    changes = []
    if old.get("parent") != current.get("parent"):
        changes.append(
            f"上级：{_parent_label(old_snapshot, feature_id)} → "
            f"{_parent_label(current_snapshot, feature_id)}"
        )
    for key, label in (("title", "名称"), ("what", "要什么"), ("why", "理由")):
        old_text = why_text(old.get(key)) if key == "why" else old.get(key)
        new_text = why_text(current.get(key)) if key == "why" else current.get(key)
        if old_text != new_text:
            changes.append(f"{label}：{_format_text(old_text)} → {_format_text(new_text)}")
    if old.get("directory") != current.get("directory"):
        changes.append(
            f"目录：{_format_text(old.get('directory'))} → "
            f"{_format_text(current.get('directory'))}"
        )
    changes.extend(_item_changes(old.get("items", []), current.get("items", [])))
    old_children = _child_ids(old)
    current_children = _child_ids(current)
    if set(old_children) == set(current_children) and old_children != current_children:
        changes.append(
            f"子功能顺序：{'、'.join(old_children)} → {'、'.join(current_children)}"
        )
    if feature_id == current_snapshot["root"]:
        changes.extend(_root_collection_changes(old, current))
    return changes


def _registered_changes(old_snapshot, current_snapshot, changes):
    for feature_id in current_snapshot["order"]:
        if feature_id not in old_snapshot["features"]:
            changes[feature_id].append("新增功能")
        else:
            changes[feature_id].extend(
                _feature_changes(old_snapshot, current_snapshot, feature_id)
            )


def _deleted_changes(old_snapshot, current_snapshot, changes):
    for deleted_id in old_snapshot["order"]:
        if deleted_id in current_snapshot["features"]:
            continue
        parent = old_snapshot["features"][deleted_id].get("parent")
        while parent is not None and parent not in current_snapshot["features"]:
            parent = old_snapshot["features"][parent].get("parent")
        target = parent if parent is not None else current_snapshot["root"]
        changes[target].append(
            f"删除子功能 {_feature_name(old_snapshot, deleted_id)}"
        )


def _skip_changes(old_skip, current_skip, current_snapshot, changes):
    if old_skip == current_skip:
        return
    root_id = current_snapshot["root"]
    added = sorted(current_skip - old_skip)
    removed = sorted(old_skip - current_skip)
    if added:
        changes[root_id].append(f"新增跳过路径：{'、'.join(added)}")
    if removed:
        changes[root_id].append(f"删除跳过路径：{'、'.join(removed)}")


def compare_feature_map(repository, requested_commit, data):
    """Attach the single, shared registration comparison to render data."""
    commit = resolve_commit(repository, requested_commit)
    current_snapshot, current_skip = _current_snapshot(repository)
    if feature_map_exists_at_commit(repository, commit):
        old_snapshot = _snapshot(load_features_at_commit(repository, commit))
        old_skip = _skip_at_commit(repository, commit)
    else:
        old_snapshot = {"root": None, "features": {}, "order": []}
        old_skip = set()

    changes = {feature_id: [] for feature_id in data["features"]}
    _registered_changes(old_snapshot, current_snapshot, changes)
    _deleted_changes(old_snapshot, current_snapshot, changes)
    _skip_changes(old_skip, current_skip, current_snapshot, changes)

    data["comparison"] = {"since": commit}
    for feature_id, feature in data["features"].items():
        feature["changes"] = changes[feature_id]
    return data


def comparison_lines(data):
    """Return one report-ready output line for each registered change."""
    paths = {}

    def feature_path(feature_id):
        if feature_id in paths:
            return paths[feature_id]
        feature = data["features"][feature_id]
        parent = feature["parent"]
        path = (
            feature["title"]
            if parent is None
            else f"{feature_path(parent)} › {feature['title']}"
        )
        paths[feature_id] = path
        return path

    lines = []
    for feature_id, feature in data["features"].items():
        for change in feature["changes"]:
            lines.append(f"{feature_path(feature_id)} [{feature_id}]：{change}")
    if not lines:
        since = data["comparison"]["since"][:7]
        lines.append(f"与 {since} 相比，功能图没有改动。")
    return lines


def add_empty_comparison(data):
    """Mark a workspace map as intentionally rendered without comparison."""
    data["comparison"] = None
    for feature in data["features"].values():
        feature["changes"] = []
    return data
