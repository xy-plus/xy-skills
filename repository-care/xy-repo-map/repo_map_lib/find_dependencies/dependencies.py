import ast
from collections import Counter, defaultdict
import re


def _first_matching_file(module_names, python_paths):
    """Return the only file of the first module name that has exactly one."""
    for name in module_names:
        suffix = "/" + name.replace(".", "/")
        matches = [
            path for path in python_paths
            if ("/" + path[:-3].removesuffix("/__init__")).endswith(suffix)
        ]
        if len(matches) == 1:
            return matches[0]
    return None


def _imported_module_names(path, statement):
    """Return, for each imported name, the module names to try in order."""
    if isinstance(statement, ast.Import):
        return [[alias.name] for alias in statement.names]
    if not isinstance(statement, ast.ImportFrom):
        return []
    base = [statement.module] if statement.module else []
    if statement.level:
        parts = path.split("/")
        if statement.level > len(parts):
            return []
        base = parts[:-statement.level] + base
    # "from . import name" never means the package itself; "import *" always does.
    fallback = [".".join(base)] if statement.module else []
    return [[".".join([*base, alias.name]), *fallback] for alias in statement.names]


def _import_targets_with_lines(path, source, python_paths):
    """Return resolved Python imports with the line of each import statement."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    return {
        (target, statement.lineno)
        for statement in ast.walk(tree)
        for module_names in _imported_module_names(path, statement)
        if (target := _first_matching_file(module_names, python_paths)) is not None
    }


def _import_targets(path, source, python_paths):
    return {
        target
        for target, _line in _import_targets_with_lines(path, source, python_paths)
    }


def find_cycles(edges):
    """Return multi-node strongly connected components and their internal edges."""
    edges = {(source, target) for source, target in edges}
    targets = defaultdict(set)
    for source, target in edges:
        targets[source].add(target)

    reachable = {}
    for start in targets:
        reached = reachable[start] = set()
        pending = [start]
        while pending:
            found = targets.get(pending.pop(), set()) - reached
            reached |= found
            pending.extend(found)

    # Two features share a cycle when each can reach the other.
    components = {
        tuple(sorted({node} | {other for other in reached if node in reachable.get(other, ())}))
        for node, reached in reachable.items()
    }
    components = sorted(component for component in components if len(component) > 1)
    cycle_edges = {
        edge for edge in edges
        if any(set(edge) <= set(component) for component in components)
    }
    return components, cycle_edges


def _mentions(source, names, boundaries):
    return {
        name
        for name in names
        # A mention must contain the complete name, so skip impossible regex searches.
        if name in source
        and re.search(
            rf"(?<![{boundaries}]){re.escape(name)}(?![{boundaries}])", source
        )
    }


def file_mentions(path, source, tracked_paths):
    """Return other mentioned paths with explicit directories and clean boundaries."""
    return _mentions(
        source,
        (target for target in tracked_paths if target != path and "/" in target),
        r"\w./-",
    )


def name_mentions(source, names):
    """Return declared names mentioned as whole words in source text."""
    return _mentions(source, names, "A-Za-z0-9_-")


def directory_mentions(
    source, directory_features, own_directory_feature, features_with_files
):
    """Return directly populated features named outside slash-delimited paths."""
    directory_names = {
        feature_id: directory.rsplit("/", 1)[-1]
        for feature_id, directory in directory_features.items()
        if feature_id in features_with_files
    }
    name_counts = Counter(directory_names.values())
    mentioned = _mentions(
        source,
        (name for name, count in name_counts.items() if name and count == 1),
        "A-Za-z0-9_/-",
    )
    return {
        feature_id
        for feature_id, name in directory_names.items()
        if feature_id != own_directory_feature and name in mentioned
    }
