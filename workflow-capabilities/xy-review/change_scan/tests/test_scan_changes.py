import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


REPOSITORY_ROOT = Path(__file__).resolve().parents[4]
SCAN_DIRECTORY = Path(__file__).resolve().parents[1]
SCANNER = SCAN_DIRECTORY / "scan_changes.py"
sys.path.insert(0, str(SCAN_DIRECTORY))
sys.path.insert(0, str(REPOSITORY_ROOT / "repository-care" / "tests"))
import scan_changes  # noqa: E402
from map_fixture import (  # noqa: E402
    commit_repository,
    initialize_git_repository,
    run_git,
    write_feature_map as write_split_feature_map,
)


def lines_text(lines):
    return "\n".join(lines) + "\n"


def duplicate_lines(count):
    return [f"shared block row {number} carries enough words" for number in range(1, count + 1)]


def complex_function():
    body = "".join(f"    if value == {number}: value += 1\n" for number in range(11))
    return f"def complex_function(value):\n{body}    return value\n"


class ScanChangesTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repository = self.root / "repository"
        self.repository.mkdir()
        initialize_git_repository(self.repository, "Test", "test@example.com")

    def write(self, relative_path, content):
        path = self.repository / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def write_feature_map(self, manifest, legacy):
        if legacy:
            self.write("repo-map/features.json", json.dumps(manifest))
        else:
            write_split_feature_map(self.repository, manifest)

    def scan(self, base, repository=None, env=None):
        return subprocess.run(
            [
                sys.executable,
                "-B",
                str(SCANNER),
                "--repo",
                str(repository or self.repository),
                "--base",
                base,
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    def scan_document(self, base):
        result = self.scan(base)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return json.loads(result.stdout)

    def scan_transition(self, before, after):
        for path, content in before.items():
            self.write(path, content)
        base = commit_repository(self.repository, "base")
        for path, content in after.items():
            target = self.repository / path
            if content is None:
                target.unlink()
            else:
                self.write(path, content)
        commit_repository(self.repository, "change")
        return self.scan_document(base)

    def scan_transition_hits(self, before, after, id_prefix):
        document = self.scan_transition(before, after)
        return [hit for hit in document["hits"] if hit["id"].startswith(id_prefix)]

    def assert_scan_error(self, result, text):
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(text, result.stdout + result.stderr)

    def test_scan_rejects_new_existing_cycle_import_entries(self):
        self.write("repo-map/skip.json", "[]\n")
        manifest = {
            "id": "root",
            "directory": "",
            "existing_cycle_imports": [{"from": "alpha", "to": "beta"}],
            "children": [
                {"id": "alpha", "directory": "alpha", "children": []},
                {"id": "beta", "directory": "beta", "children": []},
            ],
        }
        self.write_feature_map(manifest, legacy=False)
        self.write("alpha/module.py", "value = 1\n")
        self.write("beta/module.py", "value = 2\n")
        base = commit_repository(self.repository, "base")
        manifest["existing_cycle_imports"].append({"from": "beta", "to": "alpha"})
        self.write_feature_map(manifest, legacy=False)
        commit_repository(self.repository, "add cycle registry entry")

        result = self.scan(base)
        output = result.stdout + result.stderr

        self.assertEqual(result.returncode, 1, output)
        self.assertIn("名单只能删不能加", output)
        self.assertIn("beta → alpha", output)

    def test_scan_checks_cycles_when_only_base_or_head_has_either_layout(self):
        manifest = {"id": "root", "directory": "", "existing_cycle_imports": [], "children": []}
        for side in ("base", "head"):
            for legacy in (True, False):
                with self.subTest(side=side, legacy=legacy):
                    self.repository = self.root / f"{side}-{legacy}"
                    self.repository.mkdir()
                    initialize_git_repository(self.repository, "Test", "test@example.com")
                    self.write("README.md", "Feature map scan test.\n")
                    if side == "head":
                        base = commit_repository(self.repository, "base without map")
                    self.write_feature_map(manifest, legacy)
                    with_map = commit_repository(self.repository, "map")
                    if side == "base":
                        base = with_map
                        shutil.rmtree(self.repository / "repo-map")
                        commit_repository(self.repository, "remove map")

                    with patch.object(
                        scan_changes, "cycle_registry_change_errors", return_value=[]
                    ) as cycle_check:
                        scan_changes.scan_repository(self.repository, base)

                    cycle_check.assert_called_once()

    def test_changed_paths_ignore_pure_renames_and_keep_added_modified_files(self):
        self.write("modified.md", "before\n")
        self.write("deleted.md", "remove\n")
        self.write("old-name.md", "rename\n")
        base = commit_repository(self.repository, "base")

        self.write("modified.md", "after\n")
        (self.repository / "deleted.md").unlink()
        run_git(self.repository, "mv", "old-name.md", "new-name.md")
        self.write("added.md", "new\n")
        (self.repository / "link.md").symlink_to("added.md")
        commit_repository(self.repository, "changes")

        document = self.scan_document(base)

        self.assertEqual(document["changed"], ["added.md", "modified.md"])

    def test_changed_rename_reports_new_duplicate_block_in_added_lines(self):
        repeated = duplicate_lines(8)
        original = [f"filler row {number} remains in the same file" for number in range(1, 17)]
        original.extend(repeated)
        added_filler = [f"added filler row {number} remains distinct" for number in range(1, 9)]
        document = self.scan_transition(
            {"source.md": lines_text(repeated), "old-name.md": lines_text(original)},
            {"old-name.md": None,
             "new-name.md": lines_text(original + added_filler + repeated)},
        )

        self.assertEqual(document["changed"], ["new-name.md"])
        new_hits = [hit for hit in document["hits"] if hit["path"] == "new-name.md"]
        self.assertEqual([hit["line"] for hit in new_hits], [33])

    def test_renaming_and_deleting_leading_lines_keeps_old_duplicate_block(self):
        repeated = [f"stable block row {number} carries enough meaning" for number in range(1, 9)]
        leading = [f"unique leading row {number} is not repeated" for number in range(1, 5)]
        document = self.scan_transition(
            {"source.md": lines_text(repeated),
             "old-name.md": lines_text(leading + repeated)},
            {"old-name.md": None, "new-name.md": lines_text(repeated)},
        )

        self.assertEqual(document["changed"], ["new-name.md"])
        self.assertFalse(document["hits"])

    def test_deleted_files_and_gitlinks_are_not_changed_regular_files(self):
        self.write("deleted.md", "remove\n")
        base = commit_repository(self.repository, "base")
        (self.repository / "deleted.md").unlink()
        self.write("regular.md", "new regular file\n")

        subrepository = self.repository / "module"
        subrepository.mkdir()
        initialize_git_repository(subrepository, "Test", "test@example.com")
        (subrepository / "file.txt").write_text("subrepository\n", encoding="utf-8")
        commit_repository(subrepository, "subrepository")
        commit_repository(self.repository, "delete and gitlink")
        self.assertIn("160000 commit", run_git(self.repository, "ls-tree", "HEAD", "module"))

        document = self.scan_document(base)

        self.assertEqual(document["changed"], ["regular.md"])

    def test_dirty_and_untracked_worktrees_are_rejected(self):
        self.write("tracked.md", "base\n")
        base = commit_repository(self.repository, "base")
        self.write("untracked.md", "not committed\n")

        self.assert_scan_error(self.scan(base), "工作树")

        (self.repository / "untracked.md").unlink()
        self.write("tracked.md", "working change\n")
        self.assert_scan_error(self.scan(base), "工作树")

    def test_base_must_be_an_ancestor_and_must_differ_from_head(self):
        self.write("base.md", "base\n")
        commit_repository(self.repository, "base")
        run_git(self.repository, "switch", "-c", "side")
        self.write("side.md", "side\n")
        side = commit_repository(self.repository, "side")
        run_git(self.repository, "switch", "-")
        self.write("main.md", "main\n")
        head = commit_repository(self.repository, "main")

        self.assert_scan_error(self.scan(head), "--base")
        self.assert_scan_error(self.scan(side), "祖先")

    def test_repository_argument_must_name_the_repository_root(self):
        self.write("inside/file.md", "base\n")
        base = commit_repository(self.repository, "base")

        self.assert_scan_error(self.scan(base, self.repository / "inside"), "仓库根")
        self.assert_scan_error(self.scan(base, "."), "绝对路径")

    def test_skip_list_excludes_its_paths_from_changed_files(self):
        document = self.scan_transition(
            {"repo-map/skip.json": '["hidden.md"]\n',
             "hidden.md": "before\n", "shown.md": "before\n"},
            {"hidden.md": "after\n", "shown.md": "after\n"},
        )

        self.assertEqual(document["changed"], ["shown.md"])

    def test_changed_paths_use_the_base_skip_list(self):
        document = self.scan_transition(
            {"repo-map/skip.json": '["changed.py"]\n', "changed.py": "import os\n"},
            {"repo-map/skip.json": "[]\n", "changed.py": "import os\nvalue = 1\n"},
        )

        self.assertNotIn("changed.py", document["changed"])
        self.assertFalse(any(hit["path"] == "changed.py" for hit in document["hits"]))

    def test_same_commits_produce_stable_json_and_full_head(self):
        self.write("readme.md", "before\n")
        base = commit_repository(self.repository, "base")
        self.write("readme.md", "after\n")
        commit_repository(self.repository, "changes")

        first = self.scan_document(base)
        second = self.scan_document(base)

        self.assertEqual(first, second)
        self.assertRegex(first["head"], r"^[0-9a-f]{40}$")
        self.assertEqual(first["repo"], str(self.repository.resolve()))
        self.assertEqual(set(first), {"base", "changed", "head", "hits", "repo"})

    def test_hit_id_collisions_get_numeric_suffixes(self):
        hits = self.scan_transition_hits(
            {"base.md": "base\n"},
            {"changed.py": "import os, sys\n"},
            "ruff:F401:",
        )

        self.assertEqual(
            [hit["id"] for hit in hits],
            ["ruff:F401:changed.py:1", "ruff:F401:changed.py:1:2"],
        )
        self.assertEqual(
            set(hits[0]), {"id", "tool", "path", "line", "lines", "message"}
        )

    def test_line_limit_applies_only_above_1000_to_changed_code_docs_and_tests(self):
        document = self.scan_transition(
            {"base.md": "unchanged\n"},
            {"exact.md": "line\n" * 1000,
             "over.md": "line\n" * 1001,
             "data.json": "{}\n" * 1001},
        )
        hits = document["hits"]

        self.assertEqual(
            [(hit["tool"], hit["path"], hit["line"]) for hit in hits],
            [("file-lines", "over.md", 1001)],
        )
        self.assertEqual(
            hits[0]["id"], "file-lines:over-1000-lines:over.md:1001"
        )
        self.assertEqual(hits[0]["lines"], [1001, 1001])

    def duplicate_hits(self, meaningful_lines):
        return self.scan_transition_hits(
            {"source.md": lines_text(meaningful_lines)},
            {"copy.md": "\n!!!\n" + lines_text(meaningful_lines)},
            "duplicate-blocks:",
        )

    def test_duplicate_blocks_count_six_meaningful_lines_and_merge_adjacent_windows(self):
        lines = [f"meaningful line {number} carries words" for number in range(1, 9)]

        hits = self.duplicate_hits(lines)
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["path"], "copy.md")
        self.assertEqual(hits[0]["line"], 3)
        self.assertIn("source.md:1-8", hits[0]["message"])

    def test_duplicate_blocks_ignore_blank_and_punctuation_only_lines(self):
        lines = [f"shared content row {number} has words" for number in range(1, 7)]
        source = lines_text([line for content in lines for line in (content, "", "!!!")])
        copy = lines_text([line for content in lines for line in (content, "???")])
        hits = self.scan_transition_hits(
            {"source.md": source}, {"copy.md": copy}, "duplicate-blocks:"
        )
        self.assertEqual(len(hits), 1)

    def test_duplicate_blocks_ignore_python_and_rust_import_only_lines(self):
        lines = [
            "import package_one.module_one",
            "from package_two import helper_two",
            "use crate::module_three::item_three;",
            "import package_four.module_four",
            "from package_five import helper_five",
            "use crate::module_six::item_six;",
        ]

        self.assertFalse(self.duplicate_hits(lines))

    def test_duplicate_blocks_count_code_lines_across_import_lines(self):
        code_lines = [
            f"shared operation row {number} carries the same meaningful implementation"
            for number in range(1, 7)
        ]
        source = [
            line
            for number, code in enumerate(code_lines, start=1)
            for line in (code, f"import source_helpers.module_{number}")
        ]
        copy = [
            line
            for number, code in enumerate(code_lines, start=1)
            for line in (code, f"from copy_helpers_{number} import helper_{number}")
        ]
        hits = self.scan_transition_hits(
            {"source.md": lines_text(source)},
            {"copy.md": lines_text(copy)},
            "duplicate-blocks:",
        )

        self.assertEqual(len(hits), 1, hits)
        self.assertEqual((hits[0]["path"], hits[0]["line"]), ("copy.md", 1))
        self.assertIn("source.md:1-11", hits[0]["message"])

    def test_duplicate_blocks_do_not_report_five_lines(self):
        lines = [f"shared content row {number} has words" for number in range(1, 6)]

        self.assertFalse(self.duplicate_hits(lines))

    def test_duplicate_blocks_require_forty_alphanumeric_characters(self):
        lines = [f"row {number}" for number in range(1, 7)]

        self.assertFalse(self.duplicate_hits(lines))

    def test_changed_todo_files_are_scanned_for_duplicate_blocks(self):
        lines = [f"shared content row {number} has enough words" for number in range(1, 7)]
        duplicate_hits = self.scan_transition_hits(
            {"source.md": lines_text(lines)},
            {"TODO.md": lines_text(lines)},
            "duplicate-blocks:",
        )
        self.assertEqual([hit["path"] for hit in duplicate_hits], ["TODO.md"])

    def test_ruff_uses_selected_rules_without_repository_configuration(self):
        hits = self.scan_transition_hits(
            {"pyproject.toml": "[tool.ruff]\nselect = []\n", "clean.py": "import json\n"},
            {"changed.py": "import os\n"},
            "ruff:F401:",
        )

        self.assertEqual([hit["path"] for hit in hits], ["changed.py"])

    def test_renamed_file_matches_unused_imports_by_name(self):
        hits = self.scan_transition_hits(
            {"old/module.py": "from package import HOUR\n"},
            {
                "old/module.py": None,
                "new/module.py": "from package import HOUR\nfrom package import DAY\n",
            },
            "ruff:F401:",
        )

        self.assertEqual(len(hits), 1, hits)
        self.assertEqual(hits[0]["path"], "new/module.py")
        self.assertEqual(hits[0]["line"], 2)
        self.assertIn("DAY", hits[0]["message"])

    def test_unchanged_unused_local_is_suppressed_but_new_name_is_reported(self):
        hits = self.scan_transition_hits(
            {"changed.py": "def calculate():\n    unused = 1\n    return 0\n"},
            {"changed.py": "def calculate():\n    unused = 2\n    new_unused = 3\n    return 0\n"},
            "ruff:F841:",
        )

        self.assertEqual(len(hits), 1, hits)
        self.assertIn("new_unused", hits[0]["message"])

    def test_existing_complexity_is_suppressed_for_the_same_function_after_rename(self):
        source = complex_function()
        hits = self.scan_transition_hits(
            {"old/module.py": source},
            {"old/module.py": None, "new/module.py": source.replace("value == 0", "value == 100")},
            "ruff:C901:",
        )

        self.assertEqual(hits, [])

    def test_existing_structural_test_is_suppressed_by_test_name_after_rename(self):
        source = (
            "def test_same_name():\n    assert process(1) == 2\n"
            "def test_peer():\n    assert process(3) == 4\n"
        )
        hits = self.scan_transition_hits(
            {"tests/old_test.py": source},
            {"tests/old_test.py": None, "tests/new_test.py": source.replace("process(1)", "process(8)")},
            "structural-tests:",
        )

        self.assertEqual(hits, [])

    def test_existing_file_length_finding_is_suppressed_after_content_change(self):
        source = lines_text(
            [f"distinct line {number} with enough words to avoid duplicates"
             for number in range(1001)]
        )
        hits = self.scan_transition_hits(
            {"large.md": source},
            {"large.md": source.replace("distinct line 0", "changed line 0", 1)},
            "file-lines:",
        )

        self.assertEqual(hits, [])

    def test_comment_out_code_matches_only_the_same_unchanged_line(self):
        hits = self.scan_transition_hits(
            {"changed.py": "# total = 1\nvalue = 1\n"},
            {"changed.py": "# total = 1\n# fresh_total = 2\nvalue = 2\n"},
            "ruff:ERA001:",
        )

        self.assertEqual(len(hits), 1, hits)
        self.assertEqual(hits[0]["line"], 2)

    def test_only_one_of_multiple_same_text_commented_lines_is_suppressed(self):
        hits = self.scan_transition_hits(
            {"changed.py": "# total = 1  \nvalue = 1\nkeep = 1\n"},
            {"changed.py": "value = 2\nkeep = 1\n# total = 1\n# total = 1\n"},
            "ruff:ERA001:",
        )

        self.assertEqual([hit["line"] for hit in hits], [4], hits)

    def test_unchanged_duplicate_block_is_suppressed_when_another_line_changes(self):
        repeated = duplicate_lines(8)
        hits = self.scan_transition_hits(
            {"source.md": lines_text(repeated),
             "copy.md": lines_text(["old lead line is distinct", *repeated])},
            {"copy.md": lines_text(["new lead line is distinct", *repeated])},
            "duplicate-blocks:six-lines-forty-characters:copy.md:",
        )

        self.assertEqual(hits, [])

    def test_duplicate_block_with_changed_line_is_reported(self):
        original = duplicate_lines(8)
        changed = original.copy()
        changed[3] = "changed shared row carries enough words to stay duplicated"
        hits = self.scan_transition_hits(
            {"source.md": lines_text(original), "copy.md": lines_text(original)},
            {"source.md": lines_text(changed), "copy.md": lines_text(changed)},
            "duplicate-blocks:six-lines-forty-characters:copy.md:",
        )

        self.assertEqual(len(hits), 1, hits)
        self.assertEqual(hits[0]["lines"], [1, 8])

    def test_one_old_duplicate_hit_matches_at_most_one_new_hit(self):
        repeated = duplicate_lines(20)
        changed = repeated.copy()
        changed[9] = "changed row breaks duplicate windows but keeps enough words"
        hits = self.scan_transition_hits(
            {"source.md": lines_text(repeated), "copy.md": lines_text(repeated)},
            {"copy.md": lines_text(changed)},
            "duplicate-blocks:six-lines-forty-characters:copy.md:",
        )

        self.assertEqual(len(hits), 1, hits)

    def test_ambiguous_equal_overlap_with_old_duplicate_hits_is_reported(self):
        first = [f"first block row {number} has enough repeated words" for number in range(1, 7)]
        second = [f"second block row {number} has enough repeated words" for number in range(1, 7)]
        gap = "unique middle row separates the two repeated blocks"
        hits = self.scan_transition_hits(
            {"source.md": lines_text(first + second),
             "copy.md": lines_text(first + [gap] + second)},
            {"source.md": lines_text(first + [gap] + second),
             "copy.md": lines_text(first + [gap] + second + ["new footer line"])},
            "duplicate-blocks:six-lines-forty-characters:copy.md:",
        )

        self.assertEqual([hit["lines"] for hit in hits], [[1, 13]])

    def test_ruff_function_rules_report_the_function_definition_range(self):
        complexity = self.scan_transition_hits(
            {"base.py": "value = 1\n"},
            {"changed.py": complex_function()},
            "ruff:C901:",
        )

        self.assertEqual(len(complexity), 1, complexity)
        self.assertEqual(complexity[0]["lines"], [1, 13])

    def test_missing_python_tools_are_errors(self):
        self.write("before.py", "value = 1\n")
        base = commit_repository(self.repository, "base")
        self.write("before.py", "value = 2\n")
        commit_repository(self.repository, "python change")
        environment = dict(os.environ)
        environment["PATH"] = "/usr/bin:/bin"

        self.assert_scan_error(self.scan(base, env=environment), "ruff")

    def test_python_structural_tests_ignore_function_names_but_keep_body_names(self):
        structural = self.scan_transition_hits(
            {
                "test_old.py": "def test_old_name():\n    assert process(1) == 'old'\n"
                "def test_distinct_call():\n    assert process_old(2) == 'old'\n"
            },
            {
                "test_new.py": "def test_new_name():\n    assert process(8) == 'new'\n"
                "def test_distinct_body_name():\n    assert process_new(9) == 'new'\n"
            },
            "structural-tests:",
        )

        self.assertEqual(len(structural), 1, structural)
        self.assertEqual(structural[0]["path"], "test_new.py")
        self.assertEqual(structural[0]["lines"], [1, 2])
        self.assertIn("test_old.py", structural[0]["message"])

    def test_rust_structural_tests_ignore_function_names_but_keep_body_names(self):
        old_tests = (
            "#[test]\nfn old_test_name() {\n"
            "    // { old comment\n"
            "    let _ = r#\"old { string }\"#;\n"
            "    let _ = '}';\n"
            "    assert_eq!(super::process(1), 2);\n}\n"
            "#[test]\nfn same_assertion_other_call() { assert_eq!(super::process_old(3), 4); }\n"
        )
        new_tests = (
            "#[test]\nfn new_test_name() {\n"
            "    // } new comment\n"
            "    let _ = r#\"new { string }\"#;\n"
            "    let _ = '{';\n"
            "    assert_eq!(super::process(8), 9);\n}\n"
            "#[test]\nfn changed_call_name() { assert_eq!(super::process_new(5), 6); }\n"
        )
        structural = self.scan_transition_hits(
            {"src/old_tests.rs": old_tests},
            {"src/new_tests.rs": new_tests},
            "structural-tests:",
        )
        self.assertEqual(len(structural), 1, structural)
        self.assertEqual(structural[0]["path"], "src/new_tests.rs")
        self.assertIn("src/old_tests.rs", structural[0]["message"])

    def test_rust_structural_tests_treat_booleans_as_literals(self):
        structural = self.scan_transition_hits(
            {"src/old_tests.rs": "#[test]\nfn old_boolean_value() { let _value = true; }\n"},
            {"src/new_tests.rs": "#[test]\nfn new_boolean_value() { let _value = false; }\n"},
            "structural-tests:",
        )
        self.assertEqual(len(structural), 1, structural)
        self.assertEqual(structural[0]["path"], "src/new_tests.rs")
        self.assertIn("src/old_tests.rs", structural[0]["message"])


if __name__ == "__main__":
    unittest.main()
