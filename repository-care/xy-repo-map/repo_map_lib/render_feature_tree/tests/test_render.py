import json
import re
import subprocess
import unittest

from pathlib import Path
import sys

REPOSITORY_ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / ".git").exists()
)
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care" / "tests"))
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care" / "xy-repo-map"))
from map_fixture import (
    build_map,
    commit_repository,
    feature,
    make_repo,
    map_command_arguments,
    render_root_feature,
    run_git,
    run_map_command,
)
from repo_map_lib.render_feature_tree.feature_changes import (
    _root_collection_changes,
)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.repository = make_repo(
            self,
            {
                "README.md": "Demo repository.\n",
                "alpha/main.py": "value = 1\n",
                "branch/approved/main.py": "value = 2\n",
                "branch/future/note.bin": "not source\n",
            },
            render_root_feature(
                [
                    feature("alpha", "alpha", children=[], items=[]),
                    feature(
                        "branch",
                        "branch",
                        children=[
                            feature(
                                "approved",
                                "branch/approved",
                                children=[],
                                items=[],
                            ),
                            feature(
                                "future",
                                "branch/future",
                                items=[
                                    {
                                        "id": "draft-item",
                                        "text": "用户可以检查待确认的内容。",
                                    }
                                ],
                                children=[],
                            ),
                        ],
                        items=[],
                    ),
                ],
            ),
        )
        self.output = self.repository.parent / "rendered"
        commit_repository(
            self.repository,
            "初始图",
            username="Test",
            email="test@example.com",
        )

    def test_subrepository_membership_changes_do_not_report_order_changes(self):
        cases = (
            (["a"], ["a", "b"], ["新增子仓：b"]),
            (["a", "b"], ["a"], ["删除子仓：b"]),
        )
        for old, current, expected in cases:
            with self.subTest(old=old, current=current):
                self.assertEqual(
                    _root_collection_changes(
                        {"subrepositories": old},
                        {"subrepositories": current},
                    ),
                    expected,
                )

    def test_subrepository_order_reports_only_a_real_common_member_reorder(self):
        self.assertEqual(
            _root_collection_changes(
                {"subrepositories": ["a", "b", "c"]},
                {"subrepositories": ["b", "d", "a"]},
            ),
            [
                "新增子仓：d",
                "删除子仓：c",
                "子仓顺序：a、b → b、a",
            ],
        )

    def test_render_requires_a_comparison_commit(self):
        arguments = map_command_arguments("render", self.repository)
        arguments.extend(["--out", str(self.output)])
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("--since", result.stderr)
        self.assertFalse(self.output.exists())

    def test_render_records_an_empty_comparison_against_head(self):
        result = run_map_command("render", self.repository, self.output, since="HEAD")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads((self.output / "map-data.json").read_text(encoding="utf-8"))
        self.assertEqual(data["comparison"]["since"], subprocess.run(
            ["git", "-C", str(self.repository), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip())
        self.assertTrue(
            all(not feature["changes"] for feature in data["features"].values())
        )
        self.assertIn("没有改动", result.stdout)

    def test_render_rejects_an_unknown_comparison_commit(self):
        result = run_map_command(
            "render", self.repository, self.output, since="no-such-commit"
        )

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("no-such-commit", result.stderr)
        self.assertFalse(self.output.exists())

    def test_status_only_format_migration_has_no_registered_changes(self):
        feature_path = self.repository / "repo-map" / "features" / "alpha.json"
        original = json.loads(feature_path.read_text(encoding="utf-8"))
        historical = dict(original)
        historical["why"] = {"text": original["why"], "status": "确认"}
        historical["items"] = [
            {"id": "result", "text": "用户能得到结果。", "status": "确认"}
        ]
        feature_path.write_text(
            json.dumps(historical, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        since = commit_repository(self.repository, "旧状态格式")
        current = dict(original)
        current["items"] = [{"id": "result", "text": "用户能得到结果。"}]
        feature_path.write_text(
            json.dumps(current, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        result = run_map_command("render", self.repository, self.output, since=since)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("没有改动", result.stdout)
        data = json.loads((self.output / "map-data.json").read_text(encoding="utf-8"))
        self.assertTrue(
            all(not feature["changes"] for feature in data["features"].values())
        )

    def test_render_describes_wording_changes_in_shared_output(self):
        since = run_git(self.repository, "rev-parse", "HEAD")
        feature_path = self.repository / "repo-map" / "features" / "alpha.json"
        feature_document = json.loads(feature_path.read_text(encoding="utf-8"))
        feature_document["title"] = "Alpha 更新"
        feature_document["items"] = [
            {"id": "result", "text": "用户可以取得新版结果。"}
        ]
        feature_path.write_text(
            json.dumps(feature_document, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        result = run_map_command("render", self.repository, self.output, since=since)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads((self.output / "map-data.json").read_text(encoding="utf-8"))
        changes = data["features"]["alpha"]["changes"]
        self.assertTrue(any("名称" in change for change in changes), changes)
        self.assertTrue(any("条目" in change for change in changes), changes)
        self.assertIn("Alpha 更新", result.stdout)
        self.assertIn("名称", result.stdout)

    def test_render_writes_map_data_and_a_self_contained_page(self):
        result = run_map_command("render", self.repository, self.output, since="HEAD")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        data = json.loads((self.output / "map-data.json").read_text(encoding="utf-8"))
        expected = build_map(self.repository)
        expected["comparison"] = data["comparison"]
        for feature in expected["features"].values():
            feature["changes"] = []
        self.assertEqual(data, expected)
        self.assertEqual(data["features"]["root"].get("items"), [])
        self.assertEqual(
            data["features"]["future"].get("items"),
            [{"id": "draft-item", "text": "用户可以检查待确认的内容。"}],
        )
        self.assertNotIn('"status"', json.dumps(data, ensure_ascii=False))
        self.assertIsInstance(data["features"]["future"]["files"], list)
        self.assertNotIn("markers", data)
        page = (self.output / "index.html").read_text(encoding="utf-8")
        embedded = re.search(
            r'<script id="map-data" type="application/json">(.*?)</script>',
            page,
            re.DOTALL,
        )
        self.assertIsNotNone(embedded)
        page_data = json.loads(embedded.group(1))
        for item in data["features"].values():
            del item["files"]
        self.assertEqual(page_data, data)
        self.assertNotIn("<script src=", page)
        self.assertNotIn('<link rel="stylesheet" href=', page)
        self.assertIn("本级自己的部分", page)
        self.assertNotIn("没细分到子功能的部分", page)
        self.assertNotIn("还没实现", page)
        self.assertNotIn("没归到功能的代码或测试", page)
        self.assertNotIn("等你拍板", page)
        self.assertNotIn("起草", page)
        self.assertNotIn("你确认过", page)
        self.assertNotIn("原话：", page)
        self.assertNotIn("出处：", page)

    def test_render_does_not_write_a_page_when_the_feature_list_is_invalid(self):
        feature_path = self.repository / "repo-map" / "features" / "root.json"
        feature_path.write_text("{}", encoding="utf-8")
        result = run_map_command("render", self.repository, self.output, since="HEAD")
        self.assertEqual(result.returncode, 1)
        self.assertFalse(self.output.exists())

    def test_render_rejects_a_nonempty_output_directory(self):
        self.output.mkdir()
        keep_file = self.output / "keep.txt"
        keep_file.write_text("keep", encoding="utf-8")
        result = run_map_command("render", self.repository, self.output, since="HEAD")
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("--out 必须不存在或为空", result.stdout + result.stderr)
        self.assertEqual(keep_file.read_text(encoding="utf-8"), "keep")
