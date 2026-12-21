import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


ROOT = Path(__file__).resolve().parents[2]
COMMAND = ROOT / "repository-care" / "xy-repo-map" / "repo_map.py"
LIBRARY = ROOT / "repository-care" / "xy-repo-map"
MISSING = object()


def map_command_arguments(command, repository):
    return ["python3", "-B", str(COMMAND), command, "--repo", str(repository)]


def run_map_command(command, repository, output, *, since=None):
    arguments = [*map_command_arguments(command, repository), "--out", str(output)]
    if since is not None:
        arguments.extend(["--since", since])
    return subprocess.run(
        arguments,
        capture_output=True,
        text=True,
        check=False,
    )


sys.path.insert(0, str(ROOT / "repository-care"))
sys.path.insert(0, str(LIBRARY))
from repo_map_lib.git_repository import run_git as run_repository_git  # noqa: E402
from repo_map_lib.map_data import build_map as build_repository_map  # noqa: E402


def feature(feature_id, directory, *, children, items):
    result = {
        "id": feature_id,
        "title": feature_id.title(),
        "what": f"提供 {feature_id} 功能。",
        "why": "让功能容易使用。",
        "directory": directory,
        "children": children,
    }
    if items is not MISSING:
        result["items"] = items
    return result


def root_feature(  # noqa: PLR0913 -- expose every required root field as a keyword
    feature_id,
    directory,
    *,
    children,
    items,
    subrepositories,
    external_dependencies,
    existing_cycle_imports=MISSING,
):
    """Build a feature and keep root-only fields outside the generic factory."""
    result = feature(
        feature_id,
        directory,
        children=children,
        items=items,
    )
    if subrepositories is not MISSING:
        result["subrepositories"] = subrepositories
    if external_dependencies is not MISSING:
        result["external_dependencies"] = external_dependencies
    result["existing_cycle_imports"] = (
        [] if existing_cycle_imports is MISSING else existing_cycle_imports
    )
    return result


def empty_root_feature():
    return root_feature(
        "root",
        "",
        children=[],
        items=[],
        subrepositories=[],
        external_dependencies=[],
    )


def render_root_feature(children):
    return root_feature(
        "root",
        "",
        children=children,
        items=[],
        subrepositories=[],
        external_dependencies=[],
    )


def write_feature_map(repository, feature_tree):
    """把嵌套测试树写成每个功能一份文件。"""
    map_directory = Path(repository) / "repo-map"
    legacy_path = map_directory / "features.json"
    if legacy_path.exists():
        legacy_path.unlink()
    feature_directory = map_directory / "features"
    if feature_directory.exists():
        shutil.rmtree(feature_directory)
    feature_directory.mkdir(parents=True)

    pending = [feature_tree]
    while pending:
        feature = pending.pop()
        children = feature.get("children", [])
        document = {**feature, "children": [child["id"] for child in children]}
        path = feature_directory / f"{feature['id']}.json"
        path.write_text(
            json.dumps(document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        pending.extend(reversed(children))


def run_git(repository, *arguments):
    return run_repository_git(repository, *arguments, check=True).stdout.strip()


def configure_git_repository(
    repository,
    *,
    username="Test",
    email="test@example.invalid",
):
    run_git(repository, "config", "user.name", username)
    run_git(repository, "config", "user.email", email)


def commit_repository(
    repository,
    message,
    *,
    username="Test",
    email="test@example.invalid",
):
    configure_git_repository(repository, username=username, email=email)
    run_git(repository, "add", "-A")
    run_git(repository, "commit", "-qm", message)
    return run_git(repository, "rev-parse", "HEAD")


def initialize_git_repository(repository, username, email):
    run_git(repository, "init", "--quiet")
    run_git(repository, "config", "user.name", username)
    run_git(repository, "config", "user.email", email)


def read_feature_map(repository):
    """把拆分测试文件读回功能图的嵌套形状。"""
    feature_directory = Path(repository) / "repo-map" / "features"
    documents = {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in feature_directory.glob("*.json")
    }

    def assemble(feature_id):
        feature = dict(documents[feature_id])
        feature["children"] = [assemble(child_id) for child_id in feature["children"]]
        return feature

    roots = [
        feature_id
        for feature_id in documents
        if not any(feature_id in document["children"] for document in documents.values())
    ]
    if len(roots) != 1:
        raise ValueError(f"fixture needs one root, found {roots}")
    return assemble(roots[0])


def make_repo(test_case, files, feature_tree):
    temporary = tempfile.TemporaryDirectory()
    test_case.addCleanup(temporary.cleanup)
    repository = Path(temporary.name) / "sample-repo"
    return _make_repository(repository, files, feature_tree)


def make_cleanup_repo(test_case):
    return make_repo(
        test_case,
        {
            "README.md": "Demo.\n",
            "alpha/main.py": "value = 1\n",
            "beta/main.py": "value = 2\n",
        },
        root_feature(
            "root",
            "",
            children=[
                feature(
                    "alpha",
                    "alpha",
                    children=[],
                    items=[
                        {
                            "id": "core",
                            "text": "提供 alpha 功能。",
                        }
                    ],
                ),
                feature(
                    "beta",
                    "beta",
                    children=[],
                    items=[
                        {
                            "id": "core",
                            "text": "提供 beta 功能。",
                        }
                    ],
                ),
            ],
            items=[{"id": "core", "text": "提供 root 功能。"}],
            subrepositories=[],
            external_dependencies=[],
        ),
    )


def _make_repository(repository, files, feature_tree):
    repository.mkdir(parents=True, exist_ok=True)
    for relative, content in files.items():
        path = repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    map_directory = repository / "repo-map"
    map_directory.mkdir(parents=True, exist_ok=True)
    write_feature_map(repository, feature_tree)
    skip_path = map_directory / "skip.json"
    if not skip_path.exists():
        skip_path.write_text("[]\n", encoding="utf-8")
    run_git(repository, "init", "-q")
    run_git(repository, "add", "-A")
    return repository


def make_workspace(test_case, a_dependencies, b_dependencies):
    """Create a Git workspace whose ignored child repositories have independent maps."""
    temporary = tempfile.TemporaryDirectory()
    test_case.addCleanup(temporary.cleanup)
    workspace = Path(temporary.name) / "workspace"
    workspace.mkdir()

    for name, dependencies in (("sub-a", a_dependencies), ("sub-b", b_dependencies)):
        dependency_text = " ".join(dependencies) or "no external dependencies"
        _make_repository(
            workspace / name,
            {
                "README.md": f"Uses {dependency_text}.\n",
                "lib/main.py": "value = 1\n",
            },
            root_feature(
                "root",
                "",
                children=[
                    feature("part", "lib", children=[], items=[]),
                ],
                items=[],
                subrepositories=[],
                external_dependencies=list(dependencies),
            ),
        )

    _make_repository(
        workspace,
        {
            ".gitignore": "/sub-a/\n/sub-b/\n",
            "README.md": "Workspace root.\n",
        },
        root_feature(
            "root",
            "",
            children=[],
            items=[],
            subrepositories=["sub-a", "sub-b"],
            external_dependencies=[],
        ),
    )
    return workspace


def build_map(repository):
    result = build_repository_map(repository)
    json.dumps(result, ensure_ascii=False)
    return result
