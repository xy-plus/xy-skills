import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CHECKER = Path(__file__).resolve().parents[1] / "check_file_size.py"
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
ALLOWLIST_REASON = "用于测试的批准理由"
GIT_ENV = os.environ | {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}


class CheckFileSizeTests(unittest.TestCase):
    def create_repository(
        self,
        file_sizes: dict[str, int],
        allowlist_content: str | bytes | None = None,
    ) -> Path:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        repository = Path(temporary_directory.name)

        subprocess.run(
            ["git", "-C", str(repository), "init", "--quiet"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            ["git", "-C", str(repository), "config", "user.name", "File Size Tests"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "config",
                "--local",
                "user.email",
                "file-size-tests@example.invalid",
            ],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )

        for path, size in file_sizes.items():
            target = repository / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"x" * size)

        if allowlist_content is not None:
            content = (
                allowlist_content.encode("utf-8")
                if isinstance(allowlist_content, str)
                else allowlist_content
            )
            (repository / "large-file-allowlist.json").write_bytes(content)

        if not file_sizes and allowlist_content is None:
            (repository / "seed.txt").write_bytes(b"")

        subprocess.run(
            ["git", "-C", str(repository), "add", "--all"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            ["git", "-C", str(repository), "commit", "--quiet", "-m", "初始状态"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        return repository

    def run_checker(self, repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CHECKER), *arguments, "--repo", str(repository)],
            capture_output=True,
            text=True,
            check=False,
            env=GIT_ENV,
        )

    def assert_violation(
        self,
        result: subprocess.CompletedProcess[str],
        path: str,
        byte_count: int,
        reason: str,
    ) -> None:
        diagnostic = result.stdout + result.stderr
        self.assertEqual(result.returncode, 1, diagnostic)
        self.assertIn(path, diagnostic)
        self.assertIn(f"{byte_count} 字节", diagnostic)
        self.assertIn(reason, diagnostic)

    def assert_passes(self, result: subprocess.CompletedProcess[str]) -> None:
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_rejects_unallowlisted_blob_over_limit(self) -> None:
        repository = self.create_repository({"large.bin": 100_001})

        result = self.run_checker(repository)

        self.assert_violation(result, "large.bin", 100_001, "白名单")

    def test_rejects_allowlisted_blob_over_cap(self) -> None:
        repository = self.create_repository(
            {"large.bin": 400_001},
            json.dumps({"large.bin": ALLOWLIST_REASON}, ensure_ascii=False),
        )

        result = self.run_checker(repository)

        self.assert_violation(result, "large.bin", 400_001, "400,000")

    def test_rejects_allowlist_path_missing_from_index(self) -> None:
        repository = self.create_repository(
            {"small.bin": 1},
            json.dumps({"removed.bin": ALLOWLIST_REASON}, ensure_ascii=False),
        )

        result = self.run_checker(repository)

        self.assert_violation(result, "removed.bin", 0, "index")

    def test_rejects_allowlisted_blob_at_limit(self) -> None:
        repository = self.create_repository(
            {"ordinary.bin": 100_000},
            json.dumps({"ordinary.bin": ALLOWLIST_REASON}, ensure_ascii=False),
        )

        result = self.run_checker(repository)

        self.assert_violation(result, "ordinary.bin", 100_000, "不再需要")

    def test_rejects_blank_allowlist_reason(self) -> None:
        repository = self.create_repository(
            {"large.bin": 100_001},
            json.dumps({"large.bin": " \t\n"}),
        )

        result = self.run_checker(repository)

        self.assert_violation(result, "large.bin", 100_001, "理由")

    def test_rejects_invalid_allowlist_json(self) -> None:
        repository = self.create_repository({}, b"{")

        result = self.run_checker(repository)

        self.assert_violation(
            result,
            "large-file-allowlist.json",
            1,
            "JSON",
        )

    def test_rejects_allowlist_top_level_that_is_not_object(self) -> None:
        content = b"[]"
        repository = self.create_repository({}, content)

        result = self.run_checker(repository)

        self.assert_violation(
            result,
            "large-file-allowlist.json",
            len(content),
            "对象",
        )

    def test_rejects_non_string_allowlist_reason(self) -> None:
        allowlist = json.dumps({"large.bin": 3})
        repository = self.create_repository({"large.bin": 100_001}, allowlist)

        result = self.run_checker(repository)

        self.assert_violation(result, "large.bin", 100_001, "字符串")

    def test_rejects_duplicate_allowlist_keys(self) -> None:
        allowlist = '{"large.bin":"理由一","large.bin":"理由二"}'
        repository = self.create_repository({"large.bin": 100_001}, allowlist)

        result = self.run_checker(repository)

        self.assert_violation(result, "large.bin", 100_001, "重复")

    def test_accepts_blob_at_limit(self) -> None:
        repository = self.create_repository({"ordinary.bin": 100_000})

        result = self.run_checker(repository)

        self.assert_passes(result)

    def test_accepts_allowlisted_blob_at_cap(self) -> None:
        repository = self.create_repository(
            {"large.bin": 400_000},
            json.dumps({"large.bin": ALLOWLIST_REASON}, ensure_ascii=False),
        )

        result = self.run_checker(repository)

        self.assert_passes(result)

    def test_rejects_staged_uncommitted_large_blob(self) -> None:
        repository = self.create_repository({"pending.bin": 1})
        target = repository / "pending.bin"
        target.write_bytes(b"x" * 100_001)
        subprocess.run(
            ["git", "-C", str(repository), "add", "--", "pending.bin"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )

        result = self.run_checker(repository)

        self.assert_violation(result, "pending.bin", 100_001, "白名单")

    def test_checks_path_with_spaces_and_chinese_characters(self) -> None:
        path = "含空格 中文/文件.bin"
        repository = self.create_repository({path: 100_001})

        result = self.run_checker(repository)

        self.assert_violation(result, path, 100_001, "白名单")

    def test_escapes_newline_in_violation_path(self) -> None:
        path = "bad\nFAKE-OK.bin"
        repository = self.create_repository({path: 100_001})

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(r"bad\nFAKE-OK.bin", result.stderr)
        self.assertIn("100001 字节", result.stderr)

    def test_escapes_literal_backslash_in_violation_path(self) -> None:
        path = r"bad\nFAKE-OK.bin"
        repository = self.create_repository({path: 100_001})

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(r"bad\\nFAKE-OK.bin", result.stderr)

    def test_skips_gitlink_entry(self) -> None:
        repository = self.create_repository({})
        nested_repository = repository / "module"
        nested_repository.mkdir()
        subprocess.run(
            ["git", "-C", str(nested_repository), "init", "--quiet"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            ["git", "-C", str(nested_repository), "config", "user.name", "Nested Tests"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(nested_repository),
                "config",
                "--local",
                "user.email",
                "nested-tests@example.invalid",
            ],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        (nested_repository / "large.bin").write_bytes(b"x" * 500_000)
        subprocess.run(
            ["git", "-C", str(nested_repository), "add", "--all"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            ["git", "-C", str(nested_repository), "commit", "--quiet", "-m", "nested"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        subprocess.run(
            ["git", "-C", str(repository), "add", "--", "module"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        indexed_entries = subprocess.run(
            ["git", "-C", str(repository), "ls-files", "-s"],
            check=True,
            capture_output=True,
            env=GIT_ENV,
        )
        self.assertIn(b"160000", indexed_entries.stdout)

        result = self.run_checker(repository)

        self.assert_passes(result)

    def test_ignores_unstaged_allowlist_file(self) -> None:
        repository = self.create_repository({"large.bin": 100_001})
        (repository / "large-file-allowlist.json").write_text(
            json.dumps({"large.bin": ALLOWLIST_REASON}),
            encoding="utf-8",
        )

        result = self.run_checker(repository)

        self.assert_violation(result, "large.bin", 100_001, "白名单")

    def test_reads_staged_allowlist_version(self) -> None:
        repository = self.create_repository(
            {"large.bin": 100_001},
            json.dumps({"large.bin": ALLOWLIST_REASON}),
        )
        (repository / "large-file-allowlist.json").write_text("不是 JSON", encoding="utf-8")

        result = self.run_checker(repository)

        self.assert_passes(result)

    def test_rejects_relative_repository_path(self) -> None:
        _repository = self.create_repository({})

        result = subprocess.run(
            [sys.executable, str(CHECKER), "--repo", "relative/path"],
            capture_output=True,
            text=True,
            check=False,
            env=GIT_ENV,
        )

        diagnostic = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, diagnostic)
        self.assertIn("绝对", diagnostic)

    def test_rejects_repository_subdirectory(self) -> None:
        repository = self.create_repository({"file.txt": 1})
        subdirectory = repository / "nested"
        subdirectory.mkdir()

        result = self.run_checker(subdirectory)

        diagnostic = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, diagnostic)
        self.assertIn("仓根", diagnostic)

    def test_requires_repository_argument(self) -> None:
        self.create_repository({})

        result = subprocess.run(
            [sys.executable, str(CHECKER)],
            capture_output=True,
            text=True,
            check=False,
            env=GIT_ENV,
        )

        diagnostic = result.stdout + result.stderr
        self.assertEqual(result.returncode, 2, diagnostic)
        self.assertIn("--repo", diagnostic)

    def test_xy_skills_repository_passes_its_own_file_size_check(self) -> None:
        result = subprocess.run(
            [sys.executable, str(CHECKER), "--repo", str(REPOSITORY_ROOT)],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

if __name__ == "__main__":
    unittest.main()
