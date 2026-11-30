import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


CHECKER = Path(__file__).resolve().parents[1] / "check_todo.py"
sys.path.insert(0, str(CHECKER.parent))
from check_todo import scan_todo_text  # noqa: E402


class StatusMarkTests(unittest.TestCase):
    def test_status_marks_are_flagged(self) -> None:
        examples = (
            ("标题里的已完成分句", "## meta 写侧复用已完成，四臂复验未完成"),
            ("标题末尾的 done", "## C12 done"),
            ("句号前的已完成", "R47 已完成。"),
            ("正文里已完成分句", "写侧复用已完成，四臂复验未完成"),
            ("括号里的状态句", "（出口那半已经完成）"),
            ("表格里的已完成状态", "| R21 | 已完成 |"),
            ("表格里的强调 done", "| 迁移 | **done** |"),
            ("全角括号状态标签", "（已完成）"),
            ("半角括号状态标签", "(done)"),
            ("方头括号状态标签", "【完成】"),
            ("方括号状态标签", "[关闭]"),
            ("行首状态冒号", "已完成：补充记录"),
            ("列表项状态冒号", "- 完成：补充记录"),
            ("单独强调状态词", "**已完成**"),
            ("强调的双下划线状态词", "__done__"),
            ("关闭条件", "关闭条件：回测完成"),
            ("后关闭加中文句号", "验收后关闭。"),
            ("后关闭加英文句号", "验收后关闭."),
            ("强调符后的后关闭", "验收后关闭**。"),
            ("关闭本条", "完成后关闭本条"),
            ("关闭此条", "完成后关闭此条"),
            ("关闭该条", "完成后关闭该条"),
            ("关闭其他项", "完成后关闭其他项"),
            ("关闭其余项", "完成后关闭其余项"),
            ("未勾复选框", "- [ ] x"),
            ("大写已勾复选框", "1. [X] x"),
            ("删除线", "~~x~~"),
            ("del 删除线标签", "<del>x</del>"),
            ("s 删除线标签", "<s>x</s>"),
            ("strike 删除线标签", "<strike>x</strike>"),
            ("完成勾号", "✅"),
            ("方框勾号", "☑"),
        )
        for description, text in examples:
            with self.subTest(description=description):
                self.assertTrue(scan_todo_text(text), description)

    def test_business_phrases_are_not_status_marks(self) -> None:
        examples = (
            ("关闭 TF32", "实盘负责人关闭 TF32"),
            ("默认关闭", "默认关闭"),
            ("保持关闭", "保持关闭"),
            ("后关闭后还有并列动作", "查清未知后关闭，再核持仓"),
            ("完成后接宾语", "完成四臂复验"),
            ("未完成", "未完成"),
            ("已完成作定语", "已完成订单"),
            ("已完成的回测", "已完成的回测"),
            ("已关闭后仍有业务条件", "母单已关闭、子单终态已成交但费用未齐"),
            ("已关闭时", "连接已关闭时重连"),
            ("已关闭后还有动作", "TF32 已关闭后再比对"),
            ("已完成订单标题", "## 已完成订单的费用补查"),
            ("完成条件标签", "完成条件：余额归零"),
            ("强调的完成条件标签", "**完成条件**：余额归零"),
            ("强调的移除条件标签", "**移除条件**：文件已删"),
            ("业务并列用语", "每秒作废、重挂差额"),
            ("业务状态字段", "持久订单状态"),
            ("表格完成条件", "| 待办与完成条件 |"),
            ("表格里作为是的勾号", "| ✓ |"),
            ("行内代码中的状态词", "保留 `已完成。` 作为示例"),
            ("围栏代码中的状态词", "```text\nR47 已完成。\n```"),
            ("单个波浪号范围", "1~3"),
            ("带下划线的 done 标识符", "done_when"),
        )
        for description, text in examples:
            with self.subTest(description=description):
                self.assertFalse(scan_todo_text(text), description)

    def test_business_clause_edge_case_and_rephrasing(self) -> None:
        actual = (
            bool(scan_todo_text("前提：TF32 已关闭。")),
            bool(scan_todo_text("前提：TF32 关着。")),
        )

        self.assertEqual(actual, (True, False))

    def test_reports_the_original_line_number(self) -> None:
        hits = scan_todo_text("待办标题\n\nR47 已完成。\n")

        self.assertEqual([hit.line_number for hit in hits], [3])


class SkippedRegionTests(unittest.TestCase):
    def test_fenced_code_and_fence_lines_are_skipped(self) -> None:
        for fence in ("```", "~~~"):
            with self.subTest(fence=fence):
                text = f"{fence}\nR47 已完成。\n{fence}\n"
                self.assertFalse(scan_todo_text(text), fence)

    def test_inline_code_is_skipped(self) -> None:
        self.assertFalse(scan_todo_text("示例 `R47 已完成。` 不作状态标记"))

    def test_link_target_with_angle_brackets_is_skipped(self) -> None:
        text = "参见 [试验记录](<runs/已修复并验收（2026-09-23）.md>)"

        self.assertFalse(scan_todo_text(text))

    def test_plain_link_target_is_skipped(self) -> None:
        self.assertFalse(scan_todo_text("参见 [试验记录](runs/已收尾.md)"))

    def test_link_labels_are_not_status_tags(self) -> None:
        text = "[x](链接) [完成](链接)"

        self.assertFalse(scan_todo_text(text))

    def test_reference_definition_target_is_skipped(self) -> None:
        self.assertFalse(scan_todo_text("[试验记录]: <runs/已收尾.md>"))

    def test_autolink_is_skipped(self) -> None:
        self.assertFalse(scan_todo_text("<https://example.test/已完成>"))

    def test_bare_url_is_skipped(self) -> None:
        self.assertFalse(scan_todo_text("记录见 https://example.test/已修复"))

    def test_html_comment_is_still_scanned(self) -> None:
        self.assertTrue(scan_todo_text("<!-- R47 已完成。 -->"))


class CommandLineSupport(unittest.TestCase):
    def create_repository(self) -> Path:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        repository = Path(temporary_directory.name)
        subprocess.run(
            ["git", "-C", str(repository), "init", "--quiet"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repository), "config", "--local", "user.name", "TODO Tests"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(repository),
                "config",
                "--local",
                "user.email",
                "todo-tests@example.invalid",
            ],
            check=True,
            capture_output=True,
        )
        (repository / "seed.txt").write_text("种子文件\n", encoding="utf-8")
        subprocess.run(
            ["git", "-C", str(repository), "add", "--all"],
            check=True,
            capture_output=True,
        )
        subprocess.run(
            ["git", "-C", str(repository), "commit", "--quiet", "-m", "初始状态"],
            check=True,
            capture_output=True,
        )
        return repository

    def run_checker(self, repository: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(CHECKER), *arguments, "--repo", str(repository)],
            capture_output=True,
            text=True,
            check=False,
        )

    @staticmethod
    def git(repository: Path, *arguments: str) -> None:
        subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
        )

    def add_committed_todo(self, repository: Path, path: str, content: str | bytes) -> Path:
        target = repository / path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
        self.git(repository, "add", "--all")
        self.git(repository, "commit", "--quiet", "-m", "添加待办")
        return target


class CommandLineTests(CommandLineSupport):
    def test_clean_repository_returns_zero(self) -> None:
        repository = self.create_repository()

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reports_status_row_and_final_guidance(self) -> None:
        repository = self.create_repository()
        (repository / "TODO.md").write_text("标题\nR47 已完成。\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(
            result.stderr.splitlines(),
            [
                "TODO.md:2: 状态词收住分句：R47 已完成。",
                "TODO 只记没做完的事：做完整条删除，部分做完只删做完的部分；业务状态恰好收住分句时，改说“TF32 关着”“母单关掉后”。",
            ],
        )
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)

    def test_reads_unstaged_changes_to_tracked_todo(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "保留待办\n")
        target.write_text("R47 已完成。\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TODO.md:1: 状态词收住分句", result.stderr)

    def test_reads_untracked_todo(self) -> None:
        repository = self.create_repository()
        (repository / "TODO.md").write_text("R47 已完成。\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TODO.md:1: 状态词收住分句", result.stderr)

    def test_ignores_gitignored_todo(self) -> None:
        repository = self.create_repository()
        (repository / ".gitignore").write_text("TODO.md\n", encoding="utf-8")
        self.git(repository, "add", ".gitignore")
        self.git(repository, "commit", "--quiet", "-m", "忽略本地待办")
        (repository / "TODO.md").write_text("R47 已完成。\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_skips_tracked_todo_deleted_from_worktree(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "R47 已完成。\n")
        target.unlink()

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reports_staged_version_that_differs_from_clean_worktree(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.write_text("R47 已完成。\n", encoding="utf-8")
        self.git(repository, "add", "TODO.md")
        target.write_text("仍有待办\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            "TODO.md:1: 暂存版本与工作树不同：请先 git add 或还原 TODO.md",
            result.stderr,
        )

    def test_checks_nested_todo_but_not_similar_names(self) -> None:
        repository = self.create_repository()
        (repository / "notes").mkdir()
        (repository / "notes" / "TODO.md").write_text("R47 已完成。\n", encoding="utf-8")
        (repository / "todo.md").write_text("R48 已完成。\n", encoding="utf-8")
        (repository / "TODO.md.bak").write_text("R49 已完成。\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("notes/TODO.md:1:", result.stderr)
        self.assertNotIn("todo.md:1:", result.stderr)
        self.assertNotIn("TODO.md.bak:1:", result.stderr)

    def test_skips_symbolic_link_named_todo(self) -> None:
        repository = self.create_repository()
        (repository / "finished.md").write_text("R47 已完成。\n", encoding="utf-8")
        (repository / "TODO.md").symlink_to("finished.md")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_reports_non_utf8_todo(self) -> None:
        repository = self.create_repository()
        (repository / "TODO.md").write_bytes(b"\xff\xfe")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TODO.md:1: UTF-8 编码", result.stderr)

    def test_escapes_newline_in_path_and_escape_in_original_line(self) -> None:
        repository = self.create_repository()
        directory = repository / "bad\nFAKE"
        directory.mkdir()
        (directory / "TODO.md").write_text("R47 已完成。\x1b[31m\n", encoding="utf-8")

        result = self.run_checker(repository)

        output_lines = result.stderr.splitlines()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(output_lines), 2, result.stderr)
        self.assertIn(r"bad\nFAKE/TODO.md:1:", output_lines[0])
        self.assertIn(r"\x1b[31m", output_lines[0])

    def test_rejects_relative_repo_path(self) -> None:
        result = subprocess.run(
            [sys.executable, str(CHECKER), "--repo", "relative/path"],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_rejects_repository_subdirectory(self) -> None:
        repository = self.create_repository()
        subdirectory = repository / "nested"
        subdirectory.mkdir()

        result = self.run_checker(subdirectory)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_requires_repo_argument(self) -> None:
        result = subprocess.run(
            [sys.executable, str(CHECKER)],
            capture_output=True,
            text=True,
            check=False,
        )

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("--repo", result.stderr)


class SelfCheckTest(CommandLineSupport):
    def test_xy_skills_repository_passes_its_own_check(self) -> None:
        repository = Path(__file__).resolve().parents[3]

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
