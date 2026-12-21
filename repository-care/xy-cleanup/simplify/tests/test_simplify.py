"""Exercise simplify commands against small, real Git repositories."""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest


ROOT = next(
    parent for parent in Path(__file__).resolve().parents if (parent / ".git").exists()
)
REPOSITORY_CARE = ROOT / "repository-care"
COMMAND = REPOSITORY_CARE / "xy-cleanup" / "simplify.py"
sys.path.insert(0, str(REPOSITORY_CARE / "tests"))
from map_fixture import (  # noqa: E402
    commit_repository,
    configure_git_repository,
    feature,
    make_repo,
    make_cleanup_repo,
    root_feature,
    read_feature_map,
    run_git,
    write_feature_map,
)


FAKE_CLAUDE = """#!/usr/bin/env python3
import json
import os
from pathlib import Path
import sys

if sys.argv[1:] == ["agents", "--json", "--all"]:
    print(Path(os.environ["CLAUDE_SESSIONS"]).read_text())
    raise SystemExit(0)
Path(os.environ["CLAUDE_CALL"]).write_text(json.dumps({
    "args": sys.argv[1:],
    "cwd": os.getcwd(),
}), encoding="utf-8")
print("backgrounded · fake-id · " + sys.argv[sys.argv.index("-n") + 1])
"""


def make_owner_repository(test_case, files, feature_ids):
    feature_tree = root_feature(
        "root",
        "",
        children=[
            feature(feature_id, feature_id, children=[], items=[])
            for feature_id in feature_ids
        ],
        items=[],
        subrepositories=[],
        external_dependencies=[],
    )
    return make_repo(test_case, files, feature_tree)


class SimplifyCommandTest(unittest.TestCase):
    def setUp(self):
        self.repository = make_cleanup_repo(self)
        configure_git_repository(self.repository)
        self.base = commit_repository(self.repository, "initial")
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.bin_directory = Path(self.temporary.name) / "bin"
        self.bin_directory.mkdir()
        self.claude = self.bin_directory / "claude"
        self.claude.write_text(FAKE_CLAUDE, encoding="utf-8")
        self.claude.chmod(0o755)
        self.call_path = Path(self.temporary.name) / "claude-call.json"
        self.sessions_path = Path(self.temporary.name) / "sessions.json"
        self.sessions_path.write_text('{"sessions": []}\n', encoding="utf-8")

    def run_command(self, *arguments):
        environment = dict(os.environ)
        environment["PATH"] = str(self.bin_directory) + os.pathsep + environment["PATH"]
        environment["CLAUDE_CALL"] = str(self.call_path)
        environment["CLAUDE_SESSIONS"] = str(self.sessions_path)
        return subprocess.run(
            [sys.executable, "-B", str(COMMAND), *arguments],
            capture_output=True,
            text=True,
            check=False,
            env=environment,
        )

    def report_notes(self, *, removed=None, tests_removed=None, rewritten=None, not_reduced=None):
        return {
            "removed": [] if removed is None else removed,
            "tests_removed": [] if tests_removed is None else tests_removed,
            "rewritten": [] if rewritten is None else rewritten,
            "not_reduced": [] if not_reduced is None else not_reduced,
        }

    def run_report(self, base, notes):
        notes_path = self.repository / "notes.json"
        notes_path.write_text(
            json.dumps(notes, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return self.run_command(
            "report",
            "--repo",
            str(self.repository),
            "--base",
            base,
            "--features",
            "alpha",
            "--notes",
            str(notes_path),
        )

    def add_changed_file(self, relative, content, message):
        path = self.repository / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return commit_repository(self.repository, message)

    def commit_at(self, repository, message, days_ago):
        date = (datetime.now(timezone.utc) - timedelta(days=days_ago)).strftime(
            "%Y-%m-%dT%H:%M:%S%z"
        )
        environment = dict(os.environ)
        environment["GIT_AUTHOR_DATE"] = date
        environment["GIT_COMMITTER_DATE"] = date
        subprocess.run(["git", "-C", str(repository), "add", "-A"], check=True)
        subprocess.run(
            ["git", "-C", str(repository), "commit", "-qm", message],
            check=True,
            env=environment,
        )
        return run_git(repository, "rev-parse", "HEAD")

    def test_start_skips_when_feature_map_is_missing(self):
        map_directory = self.repository / "repo-map" / "features"
        for path in map_directory.glob("*.json"):
            path.unlink()
        map_directory.rmdir()

        result = self.run_command(
            "start", "--repo", str(self.repository), "--since", self.base
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn("没有功能图", result.stdout)
        self.assertFalse(self.call_path.exists())

    def test_start_skips_when_no_feature_is_due(self):
        result = self.run_command(
            "start", "--repo", str(self.repository), "--since", self.base
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn("没有到期功能", result.stdout)
        self.assertFalse(self.call_path.exists())

    def test_start_does_not_launch_when_the_session_name_exists(self):
        self.sessions_path.write_text(
            '{"sessions": [{"name": "精简 sample-repo"}]}\n', encoding="utf-8"
        )
        self.add_changed_file("alpha/main.py", "value = 3\n", "change alpha")

        result = self.run_command(
            "start", "--repo", str(self.repository), "--since", self.base
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(len(result.stdout.splitlines()), 1)
        self.assertIn("会话名字已存在", result.stdout)
        self.assertFalse(self.call_path.exists())

    def test_manual_start_launches_with_explicit_features_from_primary_root(self):
        result = self.run_command(
            "start", "--repo", str(self.repository), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertEqual(call["cwd"], str(self.repository))
        self.assertEqual(call["args"][:3], ["--bg", "-n", "精简 sample-repo"])
        self.assertIn(str(self.repository), call["args"][3])
        self.assertIn("alpha", call["args"][3])
        self.assertIn("alpha\t", result.stdout)

    def test_manual_named_feature_bypasses_cooldown_but_all_skips_it(self):
        marker = self.repository / "repo-map" / "marker"
        marker.write_text("recent\n", encoding="utf-8")
        recent = self.commit_at(self.repository, "recent alpha record", 3)
        marker.write_text("stale\n", encoding="utf-8")
        stale = self.commit_at(self.repository, "stale beta record", 8)
        (self.repository / "repo-map" / "simplified.json").write_text(
            json.dumps({"alpha": recent, "beta": stale}) + "\n",
            encoding="utf-8",
        )
        commit_repository(self.repository, "write simplification records")

        named = self.run_command(
            "start", "--repo", str(self.repository), "--features", "alpha"
        )
        self.assertEqual(named.returncode, 0, named.stdout + named.stderr)
        self.assertIn("alpha\t", named.stdout)
        self.assertIn("点名", named.stdout)

        self.call_path.unlink()
        all_features = self.run_command(
            "start", "--repo", str(self.repository), "--features", "全部"
        )
        self.assertEqual(all_features.returncode, 0, all_features.stdout + all_features.stderr)
        self.assertNotIn("alpha\t", all_features.stdout)
        self.assertIn("beta\t", all_features.stdout)
        self.assertIn("全部", all_features.stdout)

    def test_start_from_linked_worktree_uses_primary_name_and_directory(self):
        linked = Path(self.temporary.name) / "linked-checkout"
        subprocess.run(
            ["git", "-C", str(self.repository), "worktree", "add", "--quiet", "--detach", str(linked), self.base],
            check=True,
        )

        result = self.run_command(
            "start", "--repo", str(linked), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertEqual(call["cwd"], str(self.repository))
        self.assertEqual(call["args"][2], "精简 sample-repo")

    def test_automatic_start_selects_features_changed_since_the_merge_base(self):
        self.add_changed_file("alpha/main.py", "value = 3\n", "change alpha")

        result = self.run_command(
            "start", "--repo", str(self.repository), "--since", self.base
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alpha\t1\t这次改到", result.stdout)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertIn("alpha", call["args"][3])

    def test_automatic_start_limits_large_features_to_changed_files(self):
        (self.repository / "alpha" / "main.py").write_text(
            "value = 1\n" * 3000, encoding="utf-8"
        )
        (self.repository / "alpha" / "other.py").write_text(
            "value = 2\n" * 3000, encoding="utf-8"
        )
        self.base = commit_repository(self.repository, "add large alpha files")
        (self.repository / "alpha" / "main.py").write_text(
            "value = 3\n" * 3000, encoding="utf-8"
        )
        commit_repository(self.repository, "change one large alpha file")

        result = self.run_command(
            "start", "--repo", str(self.repository), "--since", self.base
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alpha\t3000\t这次改到\t部分文件：alpha/main.py", result.stdout)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertIn("alpha/main.py", call["args"][3])
        self.assertNotIn("alpha/other.py", call["args"][3])

    def test_automatic_start_leaves_oversized_file_for_later_when_budget_is_used(self):
        repository = make_owner_repository(
            self,
            {
                "README.md": "Demo.\n",
                "alpha/main.py": "value = 0\n",
                "beta/main.py": "value = 0\n",
            },
            ["alpha", "beta"],
        )
        configure_git_repository(repository)
        since = self.commit_at(repository, "initial", 50)
        (repository / "alpha" / "main.py").write_text(
            "value = 1\n" * 2500, encoding="utf-8"
        )
        (repository / "beta" / "main.py").write_text(
            "value = 2\n" * 5000, encoding="utf-8"
        )
        commit_repository(repository, "change alpha and oversized beta")

        result = self.run_command(
            "start", "--repo", str(repository), "--since", since
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alpha\t2500\t这次改到", result.stdout)
        self.assertNotIn("beta\t", result.stdout)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertIn("alpha", call["args"][3])
        self.assertNotIn("beta", call["args"][3])

    def test_idle_partial_feature_chooses_its_oldest_files_first(self):
        repository = make_owner_repository(
            self,
            {
                "README.md": "Demo.\n",
                "alpha/z_old.py": "value = 1\n" * 2500,
                "alpha/a_new.py": "value = 2\n" * 2500,
            },
            ["alpha"],
        )
        configure_git_repository(repository)
        self.commit_at(repository, "add old alpha files", 50)
        (repository / "alpha" / "a_new.py").write_text(
            "value = 3\n" * 2500, encoding="utf-8"
        )
        self.commit_at(repository, "change newer alpha file", 40)
        (repository / "repo-map" / "marker").write_text("now\n", encoding="utf-8")
        marker = self.commit_at(repository, "recent marker", 0)
        (repository / "repo-map" / "simplified.json").write_text(
            json.dumps({"root": marker})
            + "\n",
            encoding="utf-8",
        )
        since = commit_repository(repository, "record root simplification")

        result = self.run_command(
            "start", "--repo", str(repository), "--since", since
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("alpha\t2500\t30 天没人管\t部分文件：alpha/z_old.py", result.stdout)
        self.assertNotIn("alpha/a_new.py", result.stdout)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertIn("alpha/z_old.py", call["args"][3])
        self.assertNotIn("alpha/a_new.py", call["args"][3])

    def test_automatic_start_orders_changed_backlog_and_idle_features(self):
        children = [
            feature(f"f{index}", f"f{index}", children=[], items=[])
            for index in range(7)
        ]
        feature_tree = root_feature(
            "root",
            "",
            children=children,
            items=[],
            subrepositories=[],
            external_dependencies=[],
        )
        files = {"README.md": "Demo.\n"}
        files.update({f"f{index}/main.py": "value = 0\n" for index in range(7)})
        repository = make_repo(self, files, feature_tree)
        configure_git_repository(repository)
        self.commit_at(repository, "initial", 50)

        (repository / "f4" / "main.py").write_text("value = 4\n", encoding="utf-8")
        (repository / "f5" / "main.py").write_text("value = 5\n", encoding="utf-8")
        (repository / "repo-map" / "marker40").write_text("40\n", encoding="utf-8")
        record40 = self.commit_at(repository, "age 40 days", 40)
        (repository / "repo-map" / "marker10").write_text("10\n", encoding="utf-8")
        record10 = self.commit_at(repository, "age 10 days", 10)
        (repository / "repo-map" / "marker8").write_text("8\n", encoding="utf-8")
        record8 = self.commit_at(repository, "age 8 days", 8)
        (repository / "f1" / "main.py").write_text("value = 1\n", encoding="utf-8")
        self.commit_at(repository, "backlog change", 7)
        (repository / "repo-map" / "marker5").write_text("5\n", encoding="utf-8")
        since = self.commit_at(repository, "merge base", 5)
        (repository / "repo-map" / "marker3").write_text("3\n", encoding="utf-8")
        record3 = self.commit_at(repository, "age 3 days", 3)
        for index in (0, 2, 3):
            (repository / f"f{index}" / "main.py").write_text(
                f"value = {index + 10}\n", encoding="utf-8"
            )
        self.commit_at(repository, "current task changes", 0)
        (repository / "repo-map" / "simplified.json").write_text(
            json.dumps(
                {
                    "f0": record8,
                    "f1": record8,
                    "f2": record3,
                    "f5": record40,
                    "f6": record10,
                    "root": since,
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )

        result = self.run_command("start", "--repo", str(repository), "--since", since)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        feature_lines = [line.split("\t") for line in result.stdout.splitlines() if "\t" in line]
        self.assertEqual(
            [(line[0], line[2]) for line in feature_lines],
            [
                ("f0", "这次改到"),
                ("f3", "这次改到"),
                ("f1", "上次精简后有改动"),
                ("f4", "30 天没人管"),
                ("f5", "30 天没人管"),
            ],
        )
        self.assertNotIn("f2\t", result.stdout)
        self.assertNotIn("f6\t", result.stdout)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        self.assertIn("f4", call["args"][3])

    def test_manual_start_splits_large_feature_into_file_batches(self):
        (self.repository / "alpha" / "main.py").write_text(
            "value = 1\n" * 3000, encoding="utf-8"
        )
        (self.repository / "alpha" / "other.py").write_text(
            "value = 2\n" * 3000, encoding="utf-8"
        )
        commit_repository(self.repository, "add large alpha files")

        result = self.run_command(
            "start", "--repo", str(self.repository), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("共 2 批", result.stdout)
        call = json.loads(self.call_path.read_text(encoding="utf-8"))
        prompt = call["args"][3]
        self.assertIn("第 1 批", prompt)
        self.assertIn("第 2 批", prompt)
        self.assertIn("alpha/main.py", prompt)
        self.assertIn("alpha/other.py", prompt)

    def test_start_rejects_missing_or_conflicting_mode_before_checking_claude(self):
        for mode_arguments in ((), ("--since", self.base, "--features", "alpha")):
            with self.subTest(arguments=mode_arguments):
                result = self.run_command(
                    "start", "--repo", str(self.repository), *mode_arguments
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(self.call_path.exists())

    def test_start_rejects_a_non_ancestor_since_and_unknown_feature(self):
        cases = (
            ("--since", "f" * 40),
            ("--features", "missing"),
        )
        for mode, value in cases:
            with self.subTest(mode=mode):
                result = self.run_command(
                    "start", "--repo", str(self.repository), mode, value
                )
                self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
                self.assertFalse(self.call_path.exists())

    def test_record_saves_sorted_head_ids_and_preserves_only_existing_features(self):
        (self.repository / "repo-map" / "simplified.json").write_text(
            json.dumps({"gone": self.base, "beta": self.base}, indent=2) + "\n",
            encoding="utf-8",
        )

        result = self.run_command(
            "record", "--repo", str(self.repository), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        records = json.loads(
            (self.repository / "repo-map" / "simplified.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(records, {"alpha": run_git(self.repository, "rev-parse", "HEAD"), "beta": self.base})
        self.assertEqual(
            (self.repository / "repo-map" / "simplified.json").read_text(
                encoding="utf-8"
            ),
            json.dumps(records, indent=2, sort_keys=True) + "\n",
        )

    def test_record_unknown_feature_does_not_change_existing_file(self):
        path = self.repository / "repo-map" / "simplified.json"
        original = '{"beta": "' + "e" * 40 + '"}\n'
        path.write_text(original, encoding="utf-8")

        result = self.run_command(
            "record", "--repo", str(self.repository), "--features", "missing"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_record_rejects_duplicate_record_keys(self):
        path = self.repository / "repo-map" / "simplified.json"
        path.write_text('{"alpha": "' + "e" * 40 + '", "alpha": "' + "e" * 40 + '"}\n', encoding="utf-8")

        result = self.run_command(
            "record", "--repo", str(self.repository), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("重复", result.stdout + result.stderr)

    def test_start_rejects_malformed_simplified_record(self):
        path = self.repository / "repo-map" / "simplified.json"
        path.write_text('{"alpha": "not-a-commit"}\n', encoding="utf-8")

        result = self.run_command(
            "start", "--repo", str(self.repository), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("40 位小写", result.stdout + result.stderr)
        self.assertFalse(self.call_path.exists())

    def test_start_rejects_simplified_commit_outside_head_history(self):
        (self.repository / "repo-map" / "simplified.json").write_text(
            json.dumps({"alpha": "f" * 40}) + "\n", encoding="utf-8"
        )

        result = self.run_command(
            "start", "--repo", str(self.repository), "--features", "alpha"
        )

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("不是 HEAD 的祖先", result.stdout + result.stderr)
        self.assertFalse(self.call_path.exists())

    def test_report_mentions_unregistered_root_when_nothing_is_removed(self):
        notes = self.report_notes(
            not_reduced=[
                {"feature": "alpha", "why": "现有实现没有可安全缩短的部分。"}
            ]
        )
        result = self.run_report(self.base, notes)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "根功能没登记 used_by_repositories，这次没删没人用的东西", result.stdout
        )

    def test_report_rejects_test_entries_that_were_not_removed(self):
        notes = self.report_notes(
            tests_removed=[
                {"test": "alpha/test_alpha.py::test_still_here", "why": "不再需要。"}
            ],
            not_reduced=[
                {"feature": "alpha", "why": "现有实现没有可安全缩短的部分。"}
            ],
        )
        result = self.run_report(self.base, notes)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("notes.tests_removed 多列了未删除的测试", result.stdout)
        self.assertIn("alpha/test_alpha.py::test_still_here", result.stdout)

    def test_report_detects_removed_test_after_file_rename(self):
        old_path = self.repository / "alpha" / "test_before.py"
        new_path = self.repository / "alpha" / "test_after.py"
        old_path.write_text(
            "import unittest\n\n"
            "class AlphaTests(unittest.TestCase):\n"
            "    def test_kept(self):\n"
            "        self.assertTrue(True)\n\n"
            "    def helper(self):\n"
            "        self.assertTrue(True)\n\n"
            "    def test_removed(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        base = commit_repository(self.repository, "add tests before rename")

        subprocess.run(
            [
                "git",
                "-C",
                str(self.repository),
                "mv",
                "alpha/test_before.py",
                "alpha/test_after.py",
            ],
            check=True,
        )
        new_path.write_text(
            "import unittest\n\n"
            "class AlphaTests(unittest.TestCase):\n"
            "    def test_kept(self):\n"
            "        self.assertTrue(True)\n\n"
            "    def helper(self):\n"
            "        self.assertTrue(True)\n",
            encoding="utf-8",
        )
        commit_repository(self.repository, "rename and remove test")
        notes = self.report_notes(
            tests_removed=[
                {
                    "test": "alpha/test_before.py::AlphaTests.test_removed",
                    "why": "该测试的行为已删除。",
                }
            ],
            not_reduced=[{"feature": "alpha", "why": "保留的测试仍需覆盖。"}],
        )
        result = self.run_report(base, notes)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(
            "alpha/test_before.py::AlphaTests.test_removed", result.stdout
        )

    def test_report_requires_test_map_markdown_and_reduction_notes(self):
        self.repository.joinpath("alpha", "test_alpha.py").write_text(
            "def test_removed():\n    assert True\n", encoding="utf-8"
        )
        self.repository.joinpath("alpha", "tests.rs").write_text(
            "#[test]\nfn removed_rust_test() {}\n", encoding="utf-8"
        )
        markdown = self.repository / "alpha" / "guide.md"
        markdown.write_text("Old rule text.\n", encoding="utf-8")
        self.base = commit_repository(self.repository, "add report fixtures")

        (self.repository / "alpha" / "test_alpha.py").write_text(
            "def test_kept():\n    assert True\n", encoding="utf-8"
        )
        (self.repository / "alpha" / "tests.rs").write_text(
            "#[test]\nfn kept_rust_test() {}\n", encoding="utf-8"
        )
        markdown.write_text("New rule text.\n", encoding="utf-8")
        tree = read_feature_map(self.repository)
        tree["used_by_repositories"] = []
        tree["children"][0]["items"] = []
        write_feature_map(self.repository, tree)
        commit_repository(self.repository, "simplify alpha")

        missing = self.run_report(self.base, self.report_notes())
        self.assertEqual(missing.returncode, 1, missing.stdout + missing.stderr)
        self.assertIn("test_alpha.py::test_removed", missing.stdout)
        self.assertIn("tests.rs::removed_rust_test", missing.stdout)
        self.assertIn("alpha:core", missing.stdout)
        self.assertIn("guide.md", missing.stdout)
        self.assertIn("not_reduced", missing.stdout)

        complete_notes = self.report_notes(
            removed=[
                {
                    "what": "alpha:core",
                    "usage_trace": "README 来源和 uses 未发现使用。",
                    "reverse_search": "本仓和登记仓反查未发现使用。",
                }
            ],
            tests_removed=[
                {"test": "alpha/test_alpha.py::test_removed", "why": "重复的通过用例。"},
                {"test": "alpha/tests.rs::removed_rust_test", "why": "重复的通过用例。"},
            ],
            rewritten=[
                {
                    "file": "alpha/guide.md",
                    "before": "Old rule text.",
                    "after": "New rule text.",
                }
            ],
            not_reduced=[
                {"feature": "alpha", "why": "这个功能只有一段简单实现，已没有可安全合并的结构。"}
            ],
        )
        broken_notes = json.loads(json.dumps(complete_notes, ensure_ascii=False))
        broken_notes["rewritten"][0]["before"] = "Different source text."
        broken_notes["rewritten"][0]["after"] = "Different new text."
        bad_comparison = self.run_report(self.base, broken_notes)
        self.assertEqual(bad_comparison.returncode, 1, bad_comparison.stdout + bad_comparison.stderr)
        self.assertIn("不是基点版", bad_comparison.stdout)
        self.assertIn("Markdown 改动未写入", bad_comparison.stdout)

        complete = self.run_report(self.base, complete_notes)
        self.assertEqual(complete.returncode, 1, complete.stdout + complete.stderr)
        self.assertIn("根功能未登记 used_by_repositories 时 removed 必须为空", complete.stdout)

    def test_report_allows_empty_after_when_section_was_removed_from_existing_markdown(self):
        markdown = self.repository / "alpha" / "guide.md"
        before = "Deleted section.\n"
        markdown.write_text(before, encoding="utf-8")
        base = commit_repository(self.repository, "add markdown section")
        markdown.write_text("Remaining section.\n", encoding="utf-8")
        commit_repository(self.repository, "remove markdown section")
        notes = self.report_notes(
            rewritten=[
                {"file": "alpha/guide.md", "before": before, "after": ""}
            ],
            not_reduced=[{"feature": "alpha", "why": "保留的文件仍需维护。"}],
        )

        result = self.run_report(base, notes)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_report_rejects_empty_after_when_section_remains_in_head_markdown(self):
        markdown = self.repository / "alpha" / "guide.md"
        before = "Deleted section.\n"
        markdown.write_text(before, encoding="utf-8")
        base = commit_repository(self.repository, "add markdown section")
        markdown.write_text(before + "Remaining section.\n", encoding="utf-8")
        commit_repository(self.repository, "keep markdown section")
        notes = self.report_notes(
            rewritten=[
                {"file": "alpha/guide.md", "before": before, "after": ""}
            ],
            not_reduced=[{"feature": "alpha", "why": "保留的文件仍需维护。"}],
        )

        result = self.run_report(base, notes)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            "rewritten.after 为空但这段在 HEAD 版 alpha/guide.md 里还留着：Deleted section.",
            result.stdout + result.stderr,
        )

    def test_report_rejects_empty_after_when_only_part_of_a_section_was_removed(self):
        markdown = self.repository / "alpha" / "guide.md"
        before = "Deleted section.\nLine retained in part.\n"
        markdown.write_text(before, encoding="utf-8")
        base = commit_repository(self.repository, "add markdown section")
        markdown.write_text(
            "Line retained in part.\nRemaining section.\n", encoding="utf-8"
        )
        commit_repository(self.repository, "remove part of markdown section")
        notes = self.report_notes(
            rewritten=[
                {"file": "alpha/guide.md", "before": before, "after": ""}
            ],
            not_reduced=[{"feature": "alpha", "why": "保留的文件仍需维护。"}],
        )

        result = self.run_report(base, notes)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            "rewritten.after 为空但这段在 HEAD 版 alpha/guide.md 里还留着：Line retained in part.",
            result.stdout + result.stderr,
        )


if __name__ == "__main__":
    unittest.main()
