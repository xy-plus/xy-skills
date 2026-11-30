from dataclasses import dataclass
import json
from pathlib import Path
import re
import stat
import subprocess
import sys


REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(REPOSITORY_ROOT))
from json_validation import object_without_duplicate_keys  # noqa: E402


FEATURE_KEYS = {"id", "title", "what", "why", "directory", "items", "children"}
ROOT_REQUIRED_KEYS = {
    "subrepositories",
    "external_dependencies",
    "existing_cycle_imports",
}
ROOT_OPTIONAL_KEYS = {"used_by_repositories"}
WHY_KEYS = {"text", "status"}
ITEM_KEYS = {"id", "text", "status"}
FEATURE_ID = re.compile(r"^[a-z][a-z0-9-]*$")
FEATURE_DIRECTORY_PATH = "repo-map/features"
LEGACY_FEATURE_MAP_PATH = "repo-map/features.json"


def feature_chain(feature_id, features):
    """Yield a feature and its parents, starting at the feature itself."""
    current = feature_id
    while current is not None:
        yield current
        current = features[current]["parent"]


def features_by_id(document):
    """Return a nested feature document indexed by feature id."""
    result = {}
    pending = [document]
    while pending:
        feature = pending.pop()
        if not isinstance(feature, dict):
            continue
        feature_id = feature.get("id")
        if isinstance(feature_id, str):
            result[feature_id] = feature
        children = feature.get("children")
        if isinstance(children, list):
            pending.extend(reversed(children))
    return result


def is_feature_ancestor(ancestor_id, feature_id, features):
    """Return whether one feature is a strict ancestor of another."""
    return ancestor_id != feature_id and ancestor_id in feature_chain(
        feature_id, features
    )


def path_is_under(path, directory):
    """Return whether a repository-relative path belongs to a directory."""
    return directory == "" or path.startswith(directory + "/")


def deepest_directory(path, features, order):
    """Return the feature owning a path by its deepest containing directory."""
    return max(
        (
            feature_id
            for feature_id in order
            if path_is_under(path, features[feature_id]["directory"])
        ),
        key=lambda feature_id: len(features[feature_id]["directory"]),
    )


def _nonempty_text(value):
    return isinstance(value, str) and bool(value.strip())


def _safe_relative_path(value, allow_directory_marker):
    if (
        not isinstance(value, str)
        or not value
        or "\0" in value
        or value.startswith("/")
        or "\\" in value
    ):
        return False
    path = value[:-1] if allow_directory_marker and value.endswith("/") else value
    return all(part not in ("", ".", "..") for part in path.split("/"))


def _validate_feature_keys(value, allowed_keys, current, label, errors):
    missing = allowed_keys - ROOT_OPTIONAL_KEYS - value.keys()
    extra = value.keys() - allowed_keys
    for key in sorted(missing):
        if key == "items":
            errors.append(f"功能 {current} 缺少键 items")
        elif key == "directory":
            errors.append(
                f"功能 {current} 缺少键 directory；请填写该功能自己的仓内目录路径。"
            )
        elif key == "existing_cycle_imports":
            errors.append("根功能缺 existing_cycle_imports")
        else:
            errors.append(f"{label}缺少键 {key}")
    for key in sorted(extra):
        if key == "entries":
            errors.append(
                f"功能 {current}（directory {value.get('directory')!r}）不再支持 entries；"
                "请删除该字段并将文件放入对应功能目录。"
            )
        else:
            errors.append(f"{label}有多余键 {key}")


def _validate_items(value, current, errors):
    if "items" not in value:
        return
    items = value["items"]
    if not isinstance(items, list):
        errors.append(f"功能 {current} 的 items 必须是数组")
        return
    item_ids = set()
    for index, item in enumerate(items):
        _validate_item(item, index, current, item_ids, errors)


def _validate_item(item, index, current, item_ids, errors):
    item_label = f"功能 {current} 的 items[{index}]"
    if not isinstance(item, dict):
        errors.append(f"{item_label} 必须是对象")
        return
    for key in sorted(ITEM_KEYS - item.keys()):
        errors.append(f"{item_label}缺少键 {key}")
    for key in sorted(item.keys() - ITEM_KEYS):
        errors.append(f"{item_label}有多余键 {key}")
    item_id = item.get("id")
    if not isinstance(item_id, str) or FEATURE_ID.fullmatch(item_id) is None:
        errors.append(f"{item_label}.id 必须匹配 ^[a-z][a-z0-9-]*$：{item_id!r}")
    elif item_id in item_ids:
        errors.append(f"功能 {current} 的条目 id 重复：{item_id}")
    else:
        item_ids.add(item_id)
    text = item.get("text")
    if not _nonempty_text(text) or any(
        character in text for character in ("\r", "\n", "\u2028", "\u2029")
    ):
        errors.append(f"{item_label}.text 必须是非空单行字符串")
    if item.get("status") not in ("确认", "起草"):
        errors.append(f"{item_label}.status 只能是 确认、起草")


def _validate_feature_text(value, label, errors):
    for key in ("title", "what"):
        if not _nonempty_text(value.get(key)):
            errors.append(f"{label}的 {key} 必须是非空字符串")

    why = value.get("why")
    if not isinstance(why, dict):
        errors.append(f"{label}的 why 必须是对象")
    else:
        _validate_why(value, why, label, errors)


def _validate_why(value, why, label, errors):
    for key in sorted(WHY_KEYS - why.keys()):
        errors.append(f"{label}的 why 缺少键 {key}")
    for key in sorted(why.keys() - WHY_KEYS):
        errors.append(f"{label}的 why 有多余键 {key}")
    if not _nonempty_text(why.get("text")):
        errors.append(f"{label}的 why.text 必须是非空字符串")
    if why.get("status") not in ("确认", "起草"):
        errors.append(f"{label}的 why.status 只能是 确认、起草")


def _validate_feature_paths(value, parent, current, label, errors):
    directory = value.get("directory")
    if "directory" in value:
        if not isinstance(directory, str):
            actual_directory = "null" if directory is None else repr(directory)
            errors.append(
                f"功能 {current} 的 directory 必须是字符串且不能为 null，"
                f"目前为 {actual_directory}；"
                "请为该功能指定自己的仓内目录。"
            )
        elif parent is None and directory != "":
            errors.append(
                f"根功能 {current} 的 directory 必须是空字符串，目前为 {directory!r}；"
                '请改为 ""。'
            )
        elif parent is not None and not _safe_relative_path(directory, False):
            errors.append(
                f"功能 {current} 的 directory {directory!r} 必须是安全的仓内相对目录路径；"
                "请改为非空、无绝对路径、反斜线、空段、. 或 .. 的目录路径。"
            )
    if parent is None:
        _validate_root_paths(value, label, errors)


def _validate_root_paths(value, label, errors):
    subrepositories = value.get("subrepositories")
    if not isinstance(subrepositories, list) or any(
        not isinstance(path, str) for path in subrepositories
    ):
        errors.append(f"{label}的 subrepositories 必须是字符串数组")
    else:
        for path in subrepositories:
            if not _safe_relative_path(path, False):
                errors.append(
                    f"{label}的 subrepositories 必须是安全的仓内相对目录路径：{path!r}"
                )
    external_dependencies = value.get("external_dependencies")
    if not isinstance(external_dependencies, list) or any(
        not isinstance(name, str) for name in external_dependencies
    ):
        errors.append(f"{label}的 external_dependencies 必须是字符串数组")
    else:
        for name in external_dependencies:
            if not name or name.strip() != name or len(name.splitlines()) != 1:
                errors.append(
                    f"{label}的 external_dependencies 名字必须是非空字符串、首尾无空白且不含换行：{name!r}"
                )
    _validate_used_by_repositories(value, label, errors)
    _validate_existing_cycle_imports(value, label, errors)


def _validate_existing_cycle_imports(value, label, errors):
    if "existing_cycle_imports" not in value:
        return
    imports = value["existing_cycle_imports"]
    if not isinstance(imports, list):
        errors.append(f"{label}的 existing_cycle_imports 必须是数组")
        return

    seen = set()
    for index, item in enumerate(imports):
        errors.extend(_existing_cycle_import_item_errors(item, index, label, seen))


def _existing_cycle_import_item_errors(item, index, label, seen):
    item_label = f"{label}的 existing_cycle_imports[{index}]"
    if not isinstance(item, dict):
        return [f"{item_label}必须是对象"]
    errors = []
    if item.keys() != {"from", "to"}:
        errors.append(f"{item_label}必须恰有 from、to 两个键")
    source = item.get("from")
    target = item.get("to")
    if not isinstance(source, str) or not source.strip():
        errors.append(f"{item_label}.from 必须是非空字符串")
    if not isinstance(target, str) or not target.strip():
        errors.append(f"{item_label}.to 必须是非空字符串")
    if isinstance(source, str) and isinstance(target, str):
        _validate_cycle_import_edge(source, target, item_label, seen, errors)
    return errors


def _validate_cycle_import_edge(source, target, item_label, seen, errors):
    edge = (source, target)
    if source == target:
        errors.append(f"{item_label}不能自己引用：{source}")
    if edge in seen:
        errors.append(f"{item_label}不能重复：{source} → {target}")
    seen.add(edge)


def _validate_used_by_repositories(value, label, errors):
    if "used_by_repositories" not in value:
        return
    repositories = value["used_by_repositories"]
    if not isinstance(repositories, list) or any(
        not isinstance(path, str) for path in repositories
    ):
        errors.append(f"{label}的 used_by_repositories 必须是字符串数组")
        return

    seen = set()
    for index, path in enumerate(repositories):
        path_label = f"{label}的 used_by_repositories[{index}]"
        if not path or path.strip() != path:
            errors.append(f"{path_label}必须是非空且首尾无空白的字符串：{path!r}")
        if any(character in path for character in ("\n", "\r", "\u2028", "\u2029")):
            errors.append(f"{path_label}不能含换行：{path!r}")
        if path.startswith("/") or path == ".":
            errors.append(f"{path_label}必须是相对路径且不能是 '.'：{path!r}")
        if "\\" in path:
            errors.append(f"{path_label}不能含反斜线：{path!r}")
        if path in seen:
            errors.append(f"{path_label}不能重复：{path!r}")
        seen.add(path)


@dataclass
class FeatureCollection:
    features: dict
    order: list
    errors: list


def _collect_features(value, parent, collection, label):
    features = collection.features
    order = collection.order
    errors = collection.errors
    if not isinstance(value, dict):
        errors.append(f"{label}必须是对象")
        return
    root_keys = ROOT_REQUIRED_KEYS | ROOT_OPTIONAL_KEYS if parent is None else set()
    allowed_keys = FEATURE_KEYS | root_keys
    feature_id = value.get("id")
    current = feature_id if isinstance(feature_id, str) else label
    _validate_feature_keys(value, allowed_keys, current, label, errors)

    if not isinstance(feature_id, str) or FEATURE_ID.fullmatch(feature_id) is None:
        errors.append(f"{label}的 id 必须匹配 ^[a-z][a-z0-9-]*$：{feature_id!r}")
    elif feature_id in features:
        errors.append(f"功能 id 重复：{feature_id}")
    else:
        features[feature_id] = {**value, "parent": parent}
        order.append(feature_id)

    _validate_items(value, current, errors)
    _validate_feature_text(value, label, errors)
    _validate_feature_paths(value, parent, current, label, errors)
    children = value.get("children")
    if not isinstance(children, list):
        errors.append(f"{label}的 children 必须是数组")
        return
    for index, child in enumerate(children):
        child_label = f"{label}的第 {index + 1} 个子功能"
        _collect_features(child, current, collection, child_label)


def _validate_paths(features, order, tracked, errors):
    directory_owner = {}
    for feature_id in order:
        value = features[feature_id]
        directory = value.get("directory")
        if directory in directory_owner:
            errors.append(
                f"功能 {feature_id} 的 directory {directory!r} 与功能 "
                f"{directory_owner[directory]} 的目录重复；请为 {feature_id} 指定独立目录。"
            )
        else:
            directory_owner[directory] = feature_id
        if not any(path_is_under(path, directory) for path in tracked):
            errors.append(
                f"功能 {feature_id} 的 directory {directory!r} 下没有 Git 跟踪文件；"
                f"请把 {feature_id} 的文件放进目录 {directory!r} 并提交，或把 {feature_id} 的 "
                "directory 改为其文件实际所在的目录。"
            )

    for feature_id in order:
        parent_id = features[feature_id]["parent"]
        if parent_id is None:
            continue
        directory = features[feature_id]["directory"]
        parent_directory = features[parent_id]["directory"]
        if not path_is_under(directory, parent_directory):
            errors.append(
                f"功能 {feature_id} 的 directory {directory!r} 不在上级功能 "
                f"{parent_id} 的 directory {parent_directory!r} 内；"
                f"请把 {feature_id} 的目录移到 {parent_directory!r} 下。"
            )
            continue

        nearest = max(
            (
                candidate
                for candidate in order
                if candidate != feature_id
                and path_is_under(directory, features[candidate]["directory"])
            ),
            key=lambda candidate: len(features[candidate]["directory"]),
            default=None,
        )
        if nearest != parent_id:
            nearest_directory = features[nearest]["directory"] if nearest else None
            errors.append(
                f"功能 {feature_id} 的 directory {directory!r} 最近的功能目录是 "
                f"{nearest} 的 directory {nearest_directory!r}，不是上级功能 "
                f"{parent_id} 的 directory {parent_directory!r}；"
                "请调整功能树或目录嵌套，使上级目录成为最近的功能祖先。"
            )


def _feature_ids(documents, filenames):
    errors = []
    feature_ids = {}
    for filename, document in documents.items():
        label = filenames[filename]
        if not isinstance(document, dict):
            errors.append(f"{label} 的功能记录必须是对象")
            continue
        feature_id = document.get("id")
        if not isinstance(feature_id, str):
            errors.append(f"{label} 的 id 必须是字符串")
            continue
        if filename != f"{feature_id}.json":
            errors.append(
                f"{label} 的 id {feature_id!r} 与文件名 {filename!r} 不符"
            )
        if feature_id in feature_ids:
            errors.append(f"{label} 的功能 id {feature_id} 重复")
        else:
            feature_ids[feature_id] = filename
    return feature_ids, errors


def _feature_links(documents, filenames, feature_ids):
    children_by_id = {}
    parents = {}
    errors = []
    for feature_id, filename in feature_ids.items():
        label = filenames[filename]
        children = documents[filename].get("children")
        if not isinstance(children, list) or any(
            not isinstance(child_id, str) for child_id in children
        ):
            errors.append(f"{label} 的 children 必须是子功能 id 字符串数组")
            continue
        children_by_id[feature_id] = children
        for child_id in children:
            if child_id not in feature_ids:
                errors.append(f"{label} 引用的子功能 {child_id} 没有对应文件")
                continue
            parents.setdefault(child_id, []).append(feature_id)
            if parents[child_id].count(feature_id) > 1:
                errors.append(f"{label} 重复列出子功能 {child_id}")
    return children_by_id, parents, errors


def _root_feature_id(documents, filenames, feature_ids, parents):
    unlisted = [feature_id for feature_id in feature_ids if not parents.get(feature_id)]
    marked_roots = [
        feature_id
        for feature_id in unlisted
        if ROOT_REQUIRED_KEYS.intersection(documents[feature_ids[feature_id]])
    ]
    if len(marked_roots) > 1:
        labels = ", ".join(filenames[feature_ids[item]] for item in marked_roots)
        return None, [f"有多个根功能文件：{labels}"]
    if marked_roots:
        return marked_roots[0], []
    if len(unlisted) == 1:
        return unlisted[0], []
    if unlisted:
        labels = ", ".join(filenames[feature_ids[item]] for item in unlisted)
        return None, [f"有多个未被上级列出的功能文件：{labels}"]
    return None, ["功能文件之间形成环，没有根功能文件"]


def _parent_errors(root_id, filenames, feature_ids, parents):
    errors = []
    if parents.get(root_id):
        errors.append(
            f"根功能文件 {filenames[feature_ids[root_id]]} 被上级列为子功能"
        )
    for feature_id in feature_ids:
        filename = filenames[feature_ids[feature_id]]
        if feature_id != root_id and not parents.get(feature_id):
            errors.append(f"孤儿功能文件 {filename} 没有上级功能")
        if len(parents.get(feature_id, [])) > 1:
            errors.append(f"功能文件 {filename} 被多个上级列出")
    return errors


def _assemble_feature(feature_id, documents, feature_ids, children_by_id):
    feature = dict(documents[feature_ids[feature_id]])
    feature["children"] = [
        _assemble_feature(child_id, documents, feature_ids, children_by_id)
        for child_id in children_by_id[feature_id]
    ]
    return feature


def _assemble_split_features(documents, filenames):
    """按子功能 id 组装拆分清单，并返回结构错误。"""
    feature_ids, errors = _feature_ids(documents, filenames)
    children_by_id, parents, link_errors = _feature_links(
        documents,
        filenames,
        feature_ids,
    )
    errors.extend(link_errors)
    errors.extend(_feature_cycle_paths(children_by_id, feature_ids, filenames))
    root_id, root_errors = _root_feature_id(
        documents,
        filenames,
        feature_ids,
        parents,
    )
    errors.extend(root_errors)
    if root_id is not None:
        errors.extend(_parent_errors(root_id, filenames, feature_ids, parents))
    if errors or root_id is None:
        return None, errors
    return _assemble_feature(root_id, documents, feature_ids, children_by_id), []


def _feature_cycle_paths(children_by_id, feature_ids, filenames):
    colors = {}
    stack = []
    errors = []

    def visit(feature_id):
        colors[feature_id] = 1
        stack.append(feature_id)
        for child_id in children_by_id.get(feature_id, []):
            if child_id not in feature_ids:
                continue
            if colors.get(child_id) == 1:
                cycle = stack[stack.index(child_id):] + [child_id]
                errors.append(
                    "功能文件成环："
                    + " → ".join(filenames[feature_ids[item]] for item in cycle)
                )
            elif colors.get(child_id, 0) == 0:
                visit(child_id)
        stack.pop()
        colors[feature_id] = 2

    for feature_id in feature_ids:
        if colors.get(feature_id, 0) == 0:
            visit(feature_id)
    return errors


def _feature_directory(repository):
    root = Path(repository)
    legacy_path = root / LEGACY_FEATURE_MAP_PATH
    if legacy_path.exists() or legacy_path.is_symlink():
        return None, [
            f"工作树仍有 {LEGACY_FEATURE_MAP_PATH}；功能图已改为 {FEATURE_DIRECTORY_PATH}/ 目录"
        ]
    directory = root / FEATURE_DIRECTORY_PATH
    try:
        mode = directory.lstat().st_mode
    except FileNotFoundError:
        return None, [f"缺少 {FEATURE_DIRECTORY_PATH}/ 目录"]
    except OSError as error:
        return None, [f"无法读取 {FEATURE_DIRECTORY_PATH}/ 目录：{error}"]
    if not stat.S_ISDIR(mode):
        return None, [f"{FEATURE_DIRECTORY_PATH} 必须是目录"]
    return directory, []


def _read_worktree_feature_files(directory):
    try:
        entries = sorted(directory.iterdir(), key=lambda path: path.name)
    except OSError as error:
        return {}, {}, [f"无法读取 {FEATURE_DIRECTORY_PATH}/ 目录：{error}"]
    if not entries:
        return {}, {}, [f"{FEATURE_DIRECTORY_PATH}/ 目录不能为空"]
    documents = {}
    filenames = {}
    errors = []
    for path in entries:
        relative = f"{FEATURE_DIRECTORY_PATH}/{path.name}"
        try:
            mode = path.lstat().st_mode
        except OSError as error:
            errors.append(f"无法读取 {relative}：{error}")
            continue
        if not stat.S_ISREG(mode) or path.suffix != ".json":
            errors.append(f"{relative} 必须是普通 .json 文件")
            continue
        try:
            documents[path.name] = json.loads(
                path.read_text(encoding="utf-8"),
                object_pairs_hook=object_without_duplicate_keys,
            )
            filenames[path.name] = relative
        except (OSError, UnicodeError, ValueError) as error:
            errors.append(f"无法读取 {relative}：{error}")
    return documents, filenames, errors


def load_feature_tree(repository):
    """读取当前拆分清单并组装嵌套功能树。"""
    directory, errors = _feature_directory(repository)
    if errors:
        return None, errors
    documents, filenames, errors = _read_worktree_feature_files(directory)
    if errors:
        return None, errors
    return _assemble_split_features(documents, filenames)


def _run_git(repository, *arguments):
    return subprocess.run(
        ["git", "-C", str(repository), *arguments],
        capture_output=True,
        text=False,
        check=False,
    )


def _decode_git_output(content, commit, path):
    try:
        return content.decode("utf-8")
    except UnicodeDecodeError as error:
        invalid_bytes = content[error.start:error.end]
        raise ValueError(
            f"{commit}:{path} 含无效 UTF-8 字节 {invalid_bytes!r}"
        ) from error


def _git_error(result, commit, path):
    return _decode_git_output(result.stderr, commit, path).strip()


def feature_map_paths_at_commit(repository, commit):
    """列出提交中功能目录内的文件路径。"""
    result = _run_git(
        repository,
        "ls-tree",
        "-r",
        "-z",
        "--name-only",
        commit,
        "--",
        FEATURE_DIRECTORY_PATH,
    )
    if result.returncode:
        detail = _git_error(result, commit, FEATURE_DIRECTORY_PATH)
        raise ValueError(detail or f"无法读取提交 {commit}")
    listing = _decode_git_output(
        result.stdout,
        commit,
        f"{FEATURE_DIRECTORY_PATH}/ 路径列表",
    )
    return [path for path in listing.split("\0") if path]


def feature_map_path_is_feature_file(path):
    """判断提交差异路径是否属于功能图文件。"""
    return path == LEGACY_FEATURE_MAP_PATH or path.startswith(
        FEATURE_DIRECTORY_PATH + "/"
    )


def feature_map_exists_at_commit(repository, commit):
    """判断提交中是否有新旧任一布局的功能图。"""
    if feature_map_paths_at_commit(repository, commit):
        return True
    result = _run_git(repository, "show", f"{commit}:{LEGACY_FEATURE_MAP_PATH}")
    return result.returncode == 0


def load_features_at_commit(repository, commit):
    """读取提交中的功能图，供历史比较使用。"""
    # 认可记录和审查基准指向不能改写的旧提交，因此历史读取暂留单文件解析。
    # 各仓认可记录都指向迁移后提交且没有以旧提交为基准的在审分支时可删除。
    paths = feature_map_paths_at_commit(repository, commit)
    if paths:
        documents = {}
        filenames = {}
        for path in paths:
            name = path.removeprefix(FEATURE_DIRECTORY_PATH + "/")
            if "/" in name or not name.endswith(".json"):
                raise ValueError(f"{commit} 中的功能路径 {path} 必须是直接的 .json 文件")
            result = _run_git(repository, "show", f"{commit}:{path}")
            if result.returncode:
                detail = _git_error(result, commit, path)
                raise ValueError(detail or f"无法读取 {commit}:{path}")
            content = _decode_git_output(result.stdout, commit, path)
            try:
                documents[name] = json.loads(
                    content,
                    object_pairs_hook=object_without_duplicate_keys,
                )
            except (UnicodeError, ValueError) as error:
                raise ValueError(f"{commit} 中的 {path} 不是合法 JSON：{error}") from error
            filenames[name] = path
        document, errors = _assemble_split_features(documents, filenames)
        if errors:
            raise ValueError(f"{commit} 中的功能图无效：" + "\n".join(errors))
        return document

    result = _run_git(repository, "show", f"{commit}:{LEGACY_FEATURE_MAP_PATH}")
    if result.returncode:
        detail = _git_error(result, commit, LEGACY_FEATURE_MAP_PATH)
        raise ValueError(f"{commit} 中没有功能图：{detail}")
    content = _decode_git_output(result.stdout, commit, LEGACY_FEATURE_MAP_PATH)
    try:
        document = json.loads(
            content,
            object_pairs_hook=object_without_duplicate_keys,
        )
    except (UnicodeError, ValueError) as error:
        raise ValueError(f"{commit} 中的旧功能图不是合法 JSON：{error}") from error
    if not isinstance(document, dict):
        raise ValueError(f"{commit} 中的旧功能图根记录必须是对象")
    return document


def load_features(repository, tracked_paths):
    """读取并校验当前仓库的拆分功能图。"""
    document, errors = load_feature_tree(repository)
    if errors:
        return {}, [], errors

    collection = FeatureCollection({}, [], [])
    _collect_features(document, None, collection, "根功能")
    features, order, errors = collection.features, collection.order, collection.errors
    if not order or document.get("id") not in features:
        return features, order, errors or ["功能清单必须包含根功能"]
    missing_cycle_registry = "根功能缺 existing_cycle_imports"
    if errors and any(error != missing_cycle_registry for error in errors):
        return features, order, errors
    _validate_paths(features, order, tracked_paths, errors)
    return features, order, errors
