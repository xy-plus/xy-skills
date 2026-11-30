import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch


CHECKER = Path(__file__).resolve().parents[1] / "check_todo.py"
GIT_ENV = os.environ | {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1"}
from checker_test_support import run_checker_command  # noqa: E402
sys.path.insert(0, str(CHECKER.parent))
import check_todo  # noqa: E402
from check_todo import (  # noqa: E402
    CHECKER_IDENTITY_GIT_ARGUMENTS,
    main,
    read_index_blobs,
    scan_todo_text,
)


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
            ("小写已勾复选框", "- [x] x"),
            ("大写已勾复选框", "1. [X] x"),
            ("四格缩进的嵌套复选框", "    - [x] nested"),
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
            ("未勾复选框", "- [ ] x"),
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

    def test_crlf_cr_and_lf_each_advance_the_line_number(self) -> None:
        examples = (
            ("LF", "标题\nR47 已完成。", 2),
            ("CRLF", "标题\r\nR47 已完成。", 2),
            ("CR", "标题\rR47 已完成。", 2),
        )
        for ending, text, expected_line in examples:
            with self.subTest(ending=ending):
                self.assertEqual(
                    [hit.line_number for hit in scan_todo_text(text)],
                    [expected_line],
                )


class SkippedRegionTests(unittest.TestCase):
    def test_markdown_skipped_regions_do_not_report_status_words(self) -> None:
        examples = (
            ("反引号围栏及其围栏行", "```\nR47 已完成。\n```\n"),
            ("波浪号围栏及其围栏行", "~~~\nR47 已完成。\n~~~\n"),
            ("引用块里的多层围栏代码", "> > ````text\n> > R47 已完成。\n> > `````\n"),
            ("混用围栏字符不能结束代码块", "````text\n```~\nR47 已完成。\n````\n"),
            ("行内代码", "示例 `R47 已完成。` 不作状态标记"),
            ("尖括号链接目标和中文括号文件名", "参见 [试验记录](<runs/已修复并验收（2026-09-23）.md>)"),
            ("普通链接目标", "参见 [试验记录](runs/已收尾.md)"),
            ("链接文字不是状态标签", "[x](链接) [完成](链接)"),
            ("引用式链接定义目标", "[试验记录]: <runs/已收尾。md>"),
            ("完整引用文字不是状态标签", "[完成][完成记录]\n[完成记录]: /runs.md"),
            ("折叠引用文字不是状态标签", "[完成][]\n[完成]: /runs.md"),
            ("捷径引用文字不是状态标签", "[完成]\n[完成]: /runs.md"),
            ("自动链接", "<https://example.test/已完成。>"),
            ("裸 URL", "记录见 https://example.test/已完成。"),
        )
        for description, text in examples:
            with self.subTest(description=description):
                self.assertFalse(scan_todo_text(text), description)

    def test_html_comment_is_still_scanned(self) -> None:
        self.assertTrue(scan_todo_text("<!-- R47 已完成。 -->"))

    def test_fence_inside_nested_list_item_is_skipped(self) -> None:
        text = (
            "- 外层条目\n"
            "  - 内层条目\n"
            "    ````text\n"
            "    R47 已完成。\n"
            "     `````\n"
            "  - 下一个内层条目\n"
        )

        self.assertFalse(scan_todo_text(text))

    def test_list_item_end_ends_fence_before_following_body(self) -> None:
        text = "- 条目\n  ```\n  R47 已完成。\n正文 R48 已完成。\n"

        self.assertEqual(
            [(hit.line_number, hit.original) for hit in scan_todo_text(text)],
            [(4, "正文 R48 已完成。")],
        )

    def test_blockquote_end_ends_fence_before_following_body(self) -> None:
        text = "> ```\n> R47 已完成。\n正文 R48 已完成。\n"

        self.assertEqual(
            [(hit.line_number, hit.original) for hit in scan_todo_text(text)],
            [(3, "正文 R48 已完成。")],
        )

    def test_quote_marker_inside_top_level_fence_does_not_close_it(self) -> None:
        text = "```\n> ```\nR47 已完成。\n```\n正文 R48 已完成。\n"

        self.assertEqual(
            [(hit.line_number, hit.original) for hit in scan_todo_text(text)],
            [(5, "正文 R48 已完成。")],
        )

    def test_fence_inside_multiple_blockquotes_is_skipped(self) -> None:
        text = "> > ````text\n> > R47 已完成。\n> > `````\n"

        self.assertFalse(scan_todo_text(text))


class CommandLineSupport(unittest.TestCase):
    def initialize_repository(self, repository: Path) -> None:
        self.git(repository, "init", "--quiet")
        self.git(repository, "config", "--local", "user.name", "TODO Tests")
        self.git(repository, "config", "--local", "user.email", "todo-tests@example.invalid")
        (repository / "seed.txt").write_text("种子文件\n", encoding="utf-8")
        self.git(repository, "add", "--all")
        self.git(repository, "commit", "--quiet", "-m", "初始状态")

    def create_repository(self) -> Path:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        repository = Path(temporary_directory.name)
        self.initialize_repository(repository)
        return repository

    def run_checker(self, repository: Path | None) -> subprocess.CompletedProcess[str]:
        command = (
            [sys.executable, str(CHECKER)]
            if repository is None
            else [sys.executable, str(CHECKER), "--repo", str(repository)]
        )
        return run_checker_command(command, GIT_ENV)

    @staticmethod
    def git(repository: Path, *arguments: str) -> None:
        subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            env=GIT_ENV,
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

    def copy_checker_to(self, repository: Path, include_helper: bool = True) -> Path:
        checker = repository / "rules" / "xy-repo-rules" / "check_todo.py"
        checker.parent.mkdir(parents=True)
        shutil.copy2(CHECKER, checker)
        if include_helper:
            helper = repository / "repository-care" / "xy-repo-map" / "repo_map_lib"
            helper.mkdir(parents=True)
            source_helper = (
                Path(__file__).resolve().parents[3]
                / "repository-care"
                / "xy-repo-map"
                / "repo_map_lib"
                / "git_repository.py"
            )
            shutil.copy2(source_helper, helper / "git_repository.py")
        return checker

    @staticmethod
    def run_copied_checker(checker: Path, repository: Path) -> subprocess.CompletedProcess[str]:
        return run_checker_command(
            [sys.executable, str(checker), "--repo", str(repository)],
            GIT_ENV,
        )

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

    def test_skips_clean_tracked_todo_deleted_from_worktree(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.unlink()

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_scans_staged_violation_after_worktree_delete(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.write_text("R47 已完成。\n", encoding="utf-8")
        self.git(repository, "add", "TODO.md")
        target.unlink()

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TODO.md:1: 暂存版本的状态词收住分句：R47 已完成。", result.stderr)

    def test_scans_staged_violation_after_worktree_clean(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.write_text("R47 已完成。\n", encoding="utf-8")
        self.git(repository, "add", "TODO.md")
        target.write_text("仍有待办\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("TODO.md:1: 暂存版本的状态词收住分句：R47 已完成。", result.stderr)

    def test_scans_staged_violation_after_worktree_type_change(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.write_text("R47 已完成。\n", encoding="utf-8")
        self.git(repository, "add", "TODO.md")
        target.unlink()
        target.mkdir()

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn(
            "TODO.md:1: 暂存版本的状态词收住分句：R47 已完成。",
            result.stderr,
        )

    def test_skips_staged_symbolic_link_named_todo(self) -> None:
        repository = self.create_repository()
        target = repository / "docs" / "已完成"
        target.parent.mkdir()
        target.write_text("这是普通文档\n", encoding="utf-8")
        (repository / "TODO.md").symlink_to("docs/已完成")
        self.git(repository, "add", "TODO.md", "docs/已完成")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_skips_staged_gitlink_named_todo(self) -> None:
        repository = self.create_repository()
        nested_repository = repository / "TODO.md"
        nested_repository.mkdir()
        self.git(nested_repository, "init", "--quiet")
        self.git(nested_repository, "config", "--local", "user.name", "TODO Tests")
        self.git(
            nested_repository,
            "config",
            "--local",
            "user.email",
            "todo-tests@example.invalid",
        )
        (nested_repository / "seed.txt").write_text("种子文件\n", encoding="utf-8")
        self.git(nested_repository, "add", "--all")
        self.git(nested_repository, "commit", "--quiet", "-m", "R47 已完成。")
        self.git(repository, "add", "TODO.md")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_allows_clean_content_difference_between_index_and_worktree(self) -> None:
        repository = self.create_repository()
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.write_text("另一条仍未完成的待办\n", encoding="utf-8")

        result = self.run_checker(repository)

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_clean_crlf_checkout_is_not_a_staged_difference(self) -> None:
        repository = self.create_repository()
        (repository / ".gitattributes").write_text("TODO.md text eol=crlf\n", encoding="utf-8")
        self.git(repository, "add", ".gitattributes")
        self.git(repository, "commit", "--quiet", "-m", "设置待办换行属性")
        target = self.add_committed_todo(repository, "TODO.md", "仍有待办\n")
        target.unlink()
        self.git(repository, "checkout-index", "--force", "--", "TODO.md")

        self.assertIn(b"\r\n", target.read_bytes())
        self.assertEqual(self.run_checker(repository).returncode, 0)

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

    def test_escapes_literal_backslashes_in_path_and_original_line(self) -> None:
        repository = self.create_repository()
        directory = repository / r"literal\nFAKE"
        directory.mkdir()
        (directory / "TODO.md").write_text(r"R47 已完成。\x1b" + "\n", encoding="utf-8")

        result = self.run_checker(repository)

        output_lines = result.stderr.splitlines()
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(len(output_lines), 2, result.stderr)
        self.assertIn(r"literal\\nFAKE/TODO.md:1:", output_lines[0])
        self.assertIn(r"R47 已完成。\\x1b", output_lines[0])

    def test_rejects_relative_repo_path(self) -> None:
        result = self.run_checker(Path("relative/path"))

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_rejects_repository_subdirectory(self) -> None:
        repository = self.create_repository()
        subdirectory = repository / "nested"
        subdirectory.mkdir()

        result = self.run_checker(subdirectory)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)

    def test_requires_repo_argument(self) -> None:
        result = self.run_checker(None)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertIn("--repo", result.stderr)


class SelfCheckTest(CommandLineSupport):
    def test_clean_xy_skills_repository_does_not_print_a_version(self) -> None:
        repository = Path(__file__).resolve().parents[3]

        result = self.run_checker(repository)

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_checker_identity_uses_one_git_query_without_head(self) -> None:
        repository = Path(__file__).resolve().parents[3]
        common_directory = repository.parents[1] / ".git"
        result = subprocess.CompletedProcess(
            args=[],
            returncode=0,
            stdout=f"{repository}\n{common_directory}\n",
            stderr="",
        )

        with patch("check_todo.run_git", return_value=result) as run_git:
            check_todo.verify_checker_checkout()

        self.assertEqual(
            (
                CHECKER_IDENTITY_GIT_ARGUMENTS,
                run_git.call_args.args[1:],
                run_git.call_args.kwargs,
            ),
            (
                ("rev-parse", "--show-toplevel", "--path-format=absolute", "--git-common-dir"),
                CHECKER_IDENTITY_GIT_ARGUMENTS,
                {"check": False},
            ),
        )

    def test_xy_skills_checkout_path_with_newline_stays_silent(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        repository = Path(temporary_directory.name) / "line\nbreak" / "xy-skills"
        repository.mkdir(parents=True)
        self.initialize_repository(repository)
        checker = self.copy_checker_to(repository)

        result = self.run_copied_checker(checker, repository)

        self.assertEqual((result.returncode, result.stdout), (0, ""), result.stderr)

    def test_checker_without_shared_helper_exits_cleanly(self) -> None:
        repository = self.create_repository()
        checker = self.copy_checker_to(repository, include_helper=False)
        isolated_environment = GIT_ENV | {"PYTHONPATH": ""}

        result = run_checker_command(
            [sys.executable, str(checker), "--repo", str(repository)],
            isolated_environment,
        )

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("检查器不在 xy-skills 检出根里：", result.stderr)


    def test_rejects_checker_copied_into_another_git_repository(self) -> None:
        repository = self.create_repository()
        checker = self.copy_checker_to(repository)

        result = self.run_copied_checker(checker, repository)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("检查器不在 xy-skills 检出根里：", result.stderr)

    def test_rejects_checker_copied_into_non_git_directory(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        repository = Path(temporary_directory.name)
        checker = self.copy_checker_to(repository)

        result = self.run_copied_checker(checker, repository)

        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertIn("检查器不在 xy-skills 检出根里：", result.stderr)


class IndexBlobTests(unittest.TestCase):
    def test_reader_omits_non_blob_objects(self) -> None:
        repository = Path("/tmp/测试仓")
        blob_id = "a" * 40
        commit_id = "b" * 40
        blob = "待办文本\n".encode("utf-8")
        commit = b"tree " + b"c" * 40 + b"\n\nmessage\n"
        output = (
            f"{blob_id} blob {len(blob)}\n".encode("ascii")
            + blob
            + b"\n"
            + f"{commit_id} commit {len(commit)}\n".encode("ascii")
            + commit
            + b"\n"
        )
        result = subprocess.CompletedProcess(args=[], returncode=0, stdout=output, stderr=b"")

        with patch("check_todo.subprocess.run", return_value=result):
            blobs = read_index_blobs(repository, {blob_id, commit_id})

        self.assertEqual(blobs, {blob_id: blob})

    def test_missing_staged_blob_is_an_environment_error_with_exit_two(self) -> None:
        repository = Path("/tmp/测试仓")
        error_output = StringIO()
        entries = {"TODO.md": [("100644", "a" * 40)]}

        with (
            patch("check_todo.verify_checker_checkout"),
            patch("check_todo.require_repository_root", return_value=repository),
            patch("check_todo.read_index_entries", return_value=entries),
            patch("check_todo.read_index_blobs", return_value={}),
            patch("check_todo.scan_worktree_todo_files", return_value=[]),
            redirect_stderr(error_output),
            redirect_stdout(StringIO()),
        ):
            exit_code = main(["--repo", str(repository)])

        self.assertEqual(
            (exit_code, error_output.getvalue()),
            (2, "检查失败：暂存区环境错误：缺少 blob 内容：" + "a" * 40 + "\n"),
        )
