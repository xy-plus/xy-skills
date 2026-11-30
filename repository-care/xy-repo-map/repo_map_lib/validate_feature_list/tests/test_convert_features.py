import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


REPOSITORY_ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / ".git").exists()
)
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care" / "tests"))
from map_fixture import initialize_git_repository, run_git  # noqa: E402

CONVERTER = Path(
    "/data/user/xy/runs/-home-xy-quant-workspace/20261130-073551-oversize-docs/"
    "impl-repo-map/convert_features.py"
)


class FeatureConversionTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.repository = Path(temporary.name) / "sample"
        self.repository.mkdir()
        self.write("README.md", "Feature map fixture.\n")
        self.write("alpha/main.py", "value = 1\n")
        self.write("repo-map/skip.json", "[]\n")
        self.write(
            "repo-map/features.json",
            json.dumps(self.feature_tree(), ensure_ascii=False) + "\n",
        )
        initialize_git_repository(
            self.repository,
            "Feature Conversion Test",
            "feature-conversion@example.invalid",
        )
        run_git(self.repository, "add", "-A")
        run_git(self.repository, "commit", "--quiet", "-m", "legacy map")

    def feature_tree(self):
        return {
            "id": "root",
            "title": "Root",
            "what": "Provide the repository features.",
            "why": {"text": "Keep the map checkable.", "status": "确认"},
            "directory": "",
            "items": [],
            "subrepositories": [],
            "external_dependencies": [],
            "existing_cycle_imports": [],
            "children": [
                {
                    "id": "alpha",
                    "title": "Alpha",
                    "what": "Provide alpha.",
                    "why": {"text": "Make alpha available.", "status": "确认"},
                    "directory": "alpha",
                    "items": [],
                    "children": [],
                }
            ],
        }

    def write(self, relative, content):
        path = self.repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def run_converter(self, *arguments):
        return subprocess.run(
            [sys.executable, str(CONVERTER), str(self.repository), *arguments],
            cwd=REPOSITORY_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_conversion_splits_features_and_reports_equal_trees(self):
        result = self.run_converter()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("逐功能相等：是", result.stdout)
        self.assertFalse((self.repository / "repo-map" / "features.json").exists())
        root = json.loads(
            (self.repository / "repo-map" / "features" / "root.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(root["children"], ["alpha"])
        self.assertIn("root.json", result.stdout)
        self.assertIn("alpha.json", result.stdout)

    def test_revision_dry_run_writes_split_files_without_changing_repository(self):
        run_git(
            self.repository,
            "update-ref",
            "refs/remotes/origin/master",
            "HEAD",
        )
        output = self.repository.parent / "dry-run"

        result = self.run_converter(
            "--revision", "origin/master", "--output-dir", str(output)
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("逐功能相等：是", result.stdout)
        self.assertTrue((self.repository / "repo-map" / "features.json").is_file())
        self.assertTrue((output / "repo-map" / "features" / "root.json").is_file())


if __name__ == "__main__":
    unittest.main()
