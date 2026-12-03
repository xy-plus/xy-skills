import json
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SCRIPT_DIRECTORY))
import clean  # noqa: E402

SCRIPT = SCRIPT_DIRECTORY / "clean.py"


class EarlyDeleteTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temporary = Path(temporary.name)
        self.root = self.temporary / "runs"
        self.root.mkdir()
        self.project = self.root / "-home-xy-project"
        self.item = self.project / "20261120-110000-task"
        self.item.mkdir(parents=True)
        self.target = self.item / "obsolete-build"
        self.target.mkdir()
        (self.target / "output.txt").write_text("作废产物", encoding="utf-8")
        self.home = self.temporary / "home"
        settings_directory = self.home / ".claude"
        settings_directory.mkdir(parents=True)
        (settings_directory / "settings.json").write_text(
            json.dumps({"env": {"RUNS_ROOT": str(self.root)}}), encoding="utf-8")
    def run_delete(self, target):
        environment = os.environ.copy()
        environment["HOME"] = str(self.home)
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "delete-obsolete", "--target", str(target)],
            capture_output=True, text=True, check=False, env=environment,
        )

    def assert_rejected_unchanged(self, target):
        before = self.snapshot()
        result = self.run_delete(target)
        self.assertNotEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.snapshot(), before)
        return result

    def snapshot(self):
        return {path.relative_to(self.temporary):
                path.read_bytes() if path.is_file() and not path.is_symlink() else
                ("symlink", os.readlink(path)) if path.is_symlink() else None
                for path in self.temporary.rglob("*")}

    def test_delete_removes_only_the_named_item_inside_runs(self):
        sibling = self.item / "keep.txt"
        sibling.write_text("保留", encoding="utf-8")
        result = self.run_delete(self.target)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(result.stderr, "")
        self.assertFalse(self.target.exists())
        self.assertEqual(sibling.read_text(encoding="utf-8"), "保留")
        self.assertTrue(self.item.is_dir())
        self.assertTrue(self.root.is_dir())

    def test_early_delete_rejects_foreign_owned_directory_before_trash_move(self):
        owner_uid = self.target.stat().st_uid
        output, errors = io.StringIO(), io.StringIO()
        request = clean.ObsoleteDeleteRequest(
            str(self.target), self.home / ".claude" / "settings.json", output, errors,
        )

        with mock.patch("clean.os.getuid", return_value=owner_uid + 1):
            status = clean.delete_obsolete(request)

        trash = self.root / clean.TRASH_NAME
        self.assertEqual(status, 1)
        self.assertTrue(self.target.is_dir())
        self.assertTrue((self.target / "output.txt").exists())
        self.assertFalse(trash.exists())
        self.assertEqual(output.getvalue(), "")
        self.assertIn(str(self.target), errors.getvalue())
        self.assertIn(f"uid={owner_uid}", errors.getvalue())

    def test_early_delete_skips_foreign_trash_residual_and_deletes_target(self):
        trash = self.root / clean.TRASH_NAME
        residual = trash / "legacy-residual"
        foreign_directory = residual / "logs" / "leafgen"
        foreign_directory.mkdir(parents=True)
        log = foreign_directory / "run.log"
        log.write_text("keep", encoding="utf-8")
        recoverable = trash / "recoverable"
        recoverable.mkdir()
        (recoverable / "data").write_text("remove", encoding="utf-8")
        owner_uid = residual.stat().st_uid
        actual_uid = os.getuid()
        getuid_calls = 0

        def fake_foreign_owner():
            nonlocal getuid_calls
            getuid_calls += 1
            return owner_uid + 1 if getuid_calls == 1 else actual_uid

        output, errors = io.StringIO(), io.StringIO()
        request = clean.ObsoleteDeleteRequest(
            str(self.target), self.home / ".claude" / "settings.json", output, errors,
        )
        with mock.patch("clean.os.getuid", side_effect=fake_foreign_owner):
            status = clean.delete_obsolete(request)

        self.assertEqual(status, 0)
        self.assertFalse(self.target.exists())
        self.assertTrue(residual.is_dir())
        self.assertEqual(log.read_text(encoding="utf-8"), "keep")
        self.assertFalse(recoverable.exists())
        self.assertEqual(output.getvalue(), f'"{self.target}"\n')
        warnings = errors.getvalue().splitlines()
        self.assertEqual(len(warnings), 1, warnings)
        self.assertIn("warning:", warnings[0])
        self.assertIn(str(residual), warnings[0])
        self.assertIn(f"uid={owner_uid}", warnings[0])
        self.assertIn("root", warnings[0])
        self.assertNotIn("error:", warnings[0])

    def test_early_delete_stops_after_a_real_trash_recovery_error(self):
        trash = self.root / clean.TRASH_NAME
        leftover = trash / "interrupted-removal"
        leftover.mkdir(parents=True)
        (leftover / "data").write_text("preserve", encoding="utf-8")
        output, errors = io.StringIO(), io.StringIO()
        request = clean.ObsoleteDeleteRequest(
            str(self.target), self.home / ".claude" / "settings.json", output, errors,
        )
        real_remove = clean.remove_item

        def fail_recovery(path):
            if path.name == leftover.name:
                raise PermissionError("test recovery failure")
            return real_remove(path)

        with mock.patch("clean.remove_item", side_effect=fail_recovery):
            status = clean.delete_obsolete(request)

        self.assertEqual(status, 1)
        self.assertTrue(self.target.is_dir())
        self.assertTrue((self.target / "output.txt").exists())
        self.assertTrue((leftover / "data").exists())
        self.assertEqual(output.getvalue(), "")
        self.assertIn("test recovery failure", errors.getvalue())
    def test_delete_rejects_root_project_inbox_outside_and_nonliteral_targets(self):
        inbox = self.project / "xy-goal-inbox"
        session_inbox = inbox / "session-1"
        session_inbox.mkdir(parents=True)
        (session_inbox / "1.md").write_text("原话", encoding="utf-8")
        outside = self.temporary / "outside.txt"
        outside.write_text("外部数据", encoding="utf-8")
        for label, target in (
            ("runs root", self.root),
            ("project directory", self.project),
            ("whole inbox", inbox),
            ("inbox session", session_inbox),
            ("outside root", outside),
            ("relative", Path("relative/path")),
            ("nonliteral", self.item / ".." / "20261120-110000-task" / "obsolete-build"),
        ):
            with self.subTest(label=label):
                result = self.assert_rejected_unchanged(target)
                self.assertNotEqual(result.stderr, "")

    def test_delete_rejects_symlinked_parents_and_outside_symlink_targets(self):
        outside_project = self.temporary / "outside-project"
        outside_item = outside_project / "20261120-110000-task"
        outside_item.mkdir(parents=True)
        outside_data = outside_item / "data"
        outside_data.write_text("外部数据", encoding="utf-8")
        linked_project = self.root / "-linked-project"
        linked_project.symlink_to(outside_project, target_is_directory=True)
        parent_link_target = linked_project / outside_item.name / outside_data.name
        self.assert_rejected_unchanged(parent_link_target)

        outside_link = self.item / "outside-link"
        outside_link.symlink_to(outside_data)
        result = self.assert_rejected_unchanged(outside_link)
        self.assertIn("软链", result.stderr)
        self.assertEqual(outside_data.read_text(encoding="utf-8"), "外部数据")
    def test_delete_unlinks_in_root_symlink_without_touching_its_target(self):
        data = self.item / "real-data"
        data.mkdir()
        (data / "keep.txt").write_text("保留", encoding="utf-8")
        link = self.item / "linked-data"
        link.symlink_to(data, target_is_directory=True)
        result = self.run_delete(link)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(link.is_symlink())
        self.assertEqual((data / "keep.txt").read_text(encoding="utf-8"), "保留")

if __name__ == "__main__":
    unittest.main()
