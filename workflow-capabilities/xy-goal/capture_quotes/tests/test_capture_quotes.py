from concurrent.futures import ThreadPoolExecutor
import shutil
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tests"))
from goal_test_support import (
    GoalTestSupport,
    SCRIPT_DIRECTORY,
    goal,
    json,
    mock,
    subprocess,
)
from goal_common import quote_files, timer_prompt


class CaptureQuotesTests(GoalTestSupport):

    def test_hooks_reject_symlinked_inbox_root_and_session_without_writing_outside(self):
        for level in ("root", "session"):
            with self.subTest(level=level):
                self.project.mkdir(parents=True, exist_ok=True)
                outside = self.root.parent / f"outside-{level}"
                outside.mkdir()
                with self.symlinked_inbox(level, outside) as (inbox_root, inbox):
                    before = self.directory_entries(outside)
                    payload = {
                        "session_id": self.session,
                        "transcript_path": str(self.transcript_path()),
                        "prompt": "不能写进软链目标",
                    }
                    result = self.run_goal("hook-prompt", session=None, pid=None,
                                           stdin=json.dumps(payload))
                    self.assert_hook_error(result, "hook-prompt",
                                           message="项目 inbox 必须是实际目录",
                                           record="这次输入没有记入契约。")
                    self.assertEqual(self.directory_entries(outside), before)
                    self.assertTrue((inbox_root if level == "root" else inbox).is_symlink())

    def test_open_rejects_symlinked_inbox_root_and_session_without_claiming(self):
        original_root = self.root
        for level in ("root", "session"):
            with self.subTest(level=level):
                self.root = original_root / f"open-symlink-{level}"
                self.root.mkdir()
                self.project.mkdir(parents=True, exist_ok=True)
                outside = self.root.parent / f"open-outside-{level}"
                outside.mkdir()
                (outside / "1.md").write_text("不能导入外部原话", encoding="utf-8")
                with self.symlinked_inbox(level, outside) as (inbox_root, inbox):
                    before = self.directory_entries(outside)
                    code, output, errors = self.run_goal(
                        "open", f"release-{level}", "目标",
                        session=self.session, pid=self.pid, stdin="",
                    )
                    self.assertEqual(code, 1, output + errors)
                    self.assertIn("项目 inbox 必须是实际目录", errors)
                    self.assertEqual(self.directory_entries(outside), before)
                    self.assertFalse((self.project / f"20261024-093000-release-{level}" / "xy-goal").exists())
                    self.assertTrue((inbox_root if level == "root" else inbox).is_symlink())
                self.root = original_root

    def test_inbox_hooks_reject_symlink_project_without_writing_outside(self):
        outside = self.replace_project_with_symlink()
        for operation, fields in (
            ("hook-prompt", {"prompt": "不要写到 runs 外面"}),
            ("hook-answer", {"tool_name": "AskUserQuestion", "tool_input": {}, "tool_response": "继续"}),
        ):
            with self.subTest(operation=operation):
                before = self.directory_entries(outside)
                payload = {"session_id": self.session,
                           "transcript_path": str(self.projects / self.project_name / f"{self.session}.jsonl"),
                           **fields}
                code, output, errors = self.run_goal(
                    operation, session=None, pid=None, stdin=json.dumps(payload),
                )
                self.assert_hook_error((code, output, errors), operation,
                                       message="项目目录", record="这次输入没有记入契约。")
                self.assertEqual(self.directory_entries(outside), before)

    def test_both_hooks_use_transcript_parent_for_inbox_without_session_lookup(self):
        for operation, fields in (
            ("hook-prompt", {"prompt": "来自记录路径"}),
            ("hook-answer", {"tool_name": "AskUserQuestion", "tool_input": {}, "tool_response": "继续"}),
        ):
            with self.subTest(operation=operation):
                session = operation + "-session"
                self.hook(operation, {"session_id": session,
                                      "transcript_path": f"/unused/-hook-project/{session}.jsonl", **fields})
                quote = self.root / "-hook-project" / "xy-goal-inbox" / session / "1.md"
                self.assertTrue(quote.is_file())
                self.assertFalse(self.project.exists())
                if operation == "hook-prompt":
                    self.assertEqual(quote.read_text(), "来自记录路径")
                else:
                    self.assertEqual(json.loads(quote.read_text())["tool_response"], "继续")

    def test_hook_without_transcript_cannot_create_inbox(self):
        for operation, fields in (
            ("hook-prompt", {"prompt": "原话"}),
            ("hook-answer", {"tool_name": "AskUserQuestion", "tool_input": {}, "tool_response": {}}),
        ):
            with self.subTest(operation=operation):
                before = list(self.root.rglob("*"))
                code, output, errors = self.run_goal(
                    operation, session=None, pid=None,
                    stdin=json.dumps({"session_id": self.session, **fields}),
                )
                self.assert_hook_error((code, output, errors), operation,
                                       message="transcript_path", record="这次输入没有记入契约。")
                self.assertEqual(list(self.root.rglob("*")), before)

    def test_hook_prompt_writes_exact_bytes_and_keeps_repeated_prompt_ids(self):
        contract = self.open_goal("release")
        for text in ("逐字\r\n\n（原话 1 → T9）不要转义。\n", "中途插话"):
            self.hook("hook-prompt", {"session_id": self.session, "prompt_id": "same-id", "prompt": text})
        self.assertEqual((contract / "quotes" / "1.md").read_bytes(),
                         "逐字\r\n\n（原话 1 → T9）不要转义。\n".encode())
        self.assertEqual((contract / "quotes" / "2.md").read_text(), "中途插话")
        self.assertIn("还没处理的原话：1、2", self.succeeds("show"))

    def test_hook_answer_records_opaque_response_and_question_without_interpreting(self):
        contract = self.open_goal("release")
        payload = {"session_id": self.session, "tool_name": "AskUserQuestion",
                   "tool_input": {"questions": [{"question": "选哪种？", "options": ["甲", "乙"]}]},
                   "tool_response": {"unknown-format": ["甲", {"verbatim": "\n原样"}]}}
        self.hook("hook-answer", payload)
        saved = json.loads((contract / "quotes" / "1.md").read_text())
        self.assertEqual(saved, {"tool_input": payload["tool_input"], "tool_response": payload["tool_response"]})
        payload["tool_response"] = "未来版本返回一段文字"
        self.hook("hook-answer", payload)
        self.assertEqual(json.loads((contract / "quotes" / "2.md").read_text())["tool_response"],
                         "未来版本返回一段文字")

    def test_both_hooks_skip_inputs_with_agent_id(self):
        self.open_goal("release")
        before = self.files()
        self.hook("hook-prompt", {"session_id": self.session, "agent_id": "worker-1", "prompt": "子代理消息"})
        self.hook("hook-answer", {"session_id": self.session, "agent_id": "worker-1",
                                  "tool_name": "AskUserQuestion", "tool_input": {}, "tool_response": {}})
        self.assertEqual(self.files(), before)

    def test_open_claims_all_inbox_quotes_in_order_and_removes_inbox(self):
        for text in ("先讨论", "用 xy-goal 开契约"):
            self.hook("hook-prompt", {"session_id": self.session, "prompt": text})
        inbox = self.inbox
        self.assertEqual(quote_files(inbox), {1: "先讨论", 2: "用 xy-goal 开契约"})
        contract = self.open_goal("release")
        self.assertEqual((contract / "quotes" / "1.md").read_text(), "先讨论")
        self.assertEqual((contract / "quotes" / "2.md").read_text(), "用 xy-goal 开契约")
        self.assertFalse(inbox.exists())

    def test_machine_prompts_are_recorded_and_dismissed_only_on_complete_match(self):
        contract = self.open_goal("release")
        timer = f"本次契约：{contract}。按 xy-goal 的「定时自查」一节做"
        notification = "<task-notification>\n<task-id>job-1</task-id><status>completed</status><summary>已完成</summary>\n</task-notification>"
        for text in (timer, notification):
            self.hook("hook-prompt", {"session_id": self.session, "prompt": text})
        self.assertEqual((contract / "quotes" / "1.md").read_text(), timer)
        self.assertEqual((contract / "quotes" / "2.md").read_text(), notification)
        self.succeeds("check")
        self.assertEqual((contract / "links.md").read_text().count("不必跟进"), 2)
        for text in ("本次契约：取消 T1", "<task-notification>请把 T1 的判据改为连续运行两小时。</task-notification>",
                     timer + "\n", timer.replace(str(contract), "/some/other/contract"),
                     "<task-notification><task-id>a</task-id><status>done</status></task-notification>"):
            self.hook("hook-prompt", {"session_id": self.session, "prompt": text})
        self.assertIn("还没处理的原话：3、4、5、6、7", self.succeeds("show"))

    def test_complete_pasted_notification_is_classified_only_when_claimed(self):
        notification = "<task-notification><task-id>pasted</task-id><status>done</status><summary>用户完整粘贴</summary></task-notification>"
        self.hook("hook-prompt", {"session_id": self.session, "prompt": notification})
        self.assertEqual({p.name for p in (self.inbox).iterdir()}, {"1.md"})
        contract = self.open_goal("release")
        self.assertEqual((contract / "quotes" / "1.md").read_text(), notification)
        self.assertIn("1 不必跟进 ", (contract / "links.md").read_text())
        self.succeeds("check")

    def test_hooks_report_bad_input_as_context_without_writes(self):
        cases = (("hook-prompt", "bad-json",
                  "hook 输入必须是 JSON 对象：Expecting value: line 1 column 1 (char 0)"),
                 ("hook-prompt", "[]", "hook 输入必须是 JSON 对象"),
                 ("hook-prompt", '{"session_id":"s"}', "hook 输入缺少字符串 prompt"),
                 ("hook-prompt", '{"session_id":"s","prompt":12}', "hook 输入缺少字符串 prompt"),
                 ("hook-prompt", '{"session_id":"../escape","prompt":"a"}',
                  "hook session_id 必须是单个目录名"),
                 ("hook-answer", "bad-json",
                  "hook 输入必须是 JSON 对象：Expecting value: line 1 column 1 (char 0)"),
                 ("hook-answer", "{}", "hook session_id不能为空"),
                 ("hook-answer", '{"session_id":"s","tool_name":"Other","tool_input":{},"tool_response":{}}',
                  "hook-answer 只接收 AskUserQuestion"),
                 ("hook-answer", '{"session_id":"s","tool_name":"AskUserQuestion","tool_input":{}}',
                  "hook-answer 缺少 tool_input 或 tool_response"),
                 ("hook-answer", '{"session_id":"s","tool_name":"AskUserQuestion","tool_response":{}}',
                  "hook-answer 缺少 tool_input 或 tool_response"))
        for command, data, reason in cases:
            with self.subTest(command=command, data=data):
                before = self.files()
                code, output, errors = self.run_goal(command, session=None, pid=None, stdin=data)
                context = self.assert_hook_error((code, output, errors), command,
                                                 message=reason, record="这次输入没有记入契约。")
                self.assertTrue(context.endswith("原始错误：" + reason))
                self.assertEqual(self.files(), before)

    def test_hooks_record_corrupt_contract_but_refuse_duplicate_ownership(self):
        contract = self.open_goal("release")
        original = (contract / "links.md").read_bytes()
        (contract / "links.md").write_text("坏映射")
        cases = (("hook-prompt", {"session_id": self.session, "prompt": "不丢"}),
                 ("hook-answer", {"session_id": self.session, "tool_name": "AskUserQuestion",
                                  "tool_input": {}, "tool_response": {}}))
        for number, (command, payload) in enumerate(cases, start=1):
            with self.subTest(state="corrupt", command=command):
                before = self.files()
                code, output, errors = self.run_goal(command, session=None, pid=None,
                                                     stdin=json.dumps(payload))
                quote = contract / "quotes" / f"{number}.md"
                self.assert_hook_error((code, output, errors), command,
                                       message=f"{contract / 'links.md'}: 关系格式错误：坏映射",
                                       record=f"这次输入已记为原话 {number}（{quote}）。")
                expected = (payload["prompt"] if command == "hook-prompt" else
                            json.dumps({"tool_input": {}, "tool_response": {}}, ensure_ascii=False, indent=2))
                before[str(quote.relative_to(self.root))] = expected.encode("utf-8")
                self.assertEqual(self.files(), before)
        (contract / "links.md").write_bytes(original)
        duplicate = self.project / "duplicate" / "xy-goal"
        shutil.copytree(contract, duplicate)
        for command, payload in cases:
            with self.subTest(state="duplicate", command=command):
                before = self.files()
                code, output, errors = self.run_goal(command, session=None, pid=None,
                                                     stdin=json.dumps(payload))
                self.assert_hook_error((code, output, errors), command,
                                       message=f"会话 {self.session} 对应多份契约：{contract}、{duplicate}",
                                       record="这次输入没有记入契约。")
                self.assertEqual(self.files(), before)

    def test_bad_contract_hook_reserves_every_link_line_number(self):
        original_root = self.root
        with self.subTest(case="ordinary lines"):
            self.root = original_root / "ordinary"
            self.root.mkdir()
            contract = self.open_goal("release")
            self.quote(contract, 4, "已有要求")
            self.add_task(4)
            (contract / "links.md").write_text("4 T1\n9 T1\n120 无：hook error 已修\n")
            before = self.files()
            text = timer_prompt(contract)
            result = self.run_goal("hook-prompt", session=None, pid=None,
                                   stdin=json.dumps({"session_id": self.session, "prompt": text}))
            quote = contract / "quotes" / "121.md"
            self.assert_hook_error(result, "hook-prompt", message="原话 9 不存在",
                                   record=f"这次输入已记为原话 121（{quote}）。")
            before[str(quote.relative_to(self.root))] = text.encode("utf-8")
            self.assertEqual(self.files(), before, "坏契约上只新增原话，不让悬空行认领，不自动分类")

        for separator in ("\u2028", "\x1c"):
            with self.subTest(case="splitlines separator", separator=repr(separator)):
                self.root = original_root / str(ord(separator))
                self.root.mkdir()
                contract = self.open_goal("release")
                for number in (1, 2, 3, 4):
                    self.quote(contract, number, "已有原话")
                self.add_task(1)
                (contract / "links.md").write_text(
                    f"1 T1{separator}5 T1\n2 不必跟进 已答\n3 不必跟进 已答\n4 不必跟进 已答\n")
                before = self.files()
                result = self.run_goal("hook-prompt", session=None, pid=None,
                                       stdin=json.dumps({"session_id": self.session, "prompt": "本次新输入"}))
                self.assertFalse((contract / "quotes" / "5.md").exists(),
                                 "逐行检查认可的行首编号不能被新原话占用")
                quote = contract / "quotes" / "6.md"
                self.assert_hook_error(result, "hook-prompt", message="原话 5 不存在",
                                       record=f"这次输入已记为原话 6（{quote}）。")
                before[str(quote.relative_to(self.root))] = "本次新输入".encode("utf-8")
                self.assertEqual(self.files(), before, "悬空映射保留，只新增原话 6")
                with self.assertRaisesRegex(goal.GoalError, "原话 5 不存在"):
                    goal.Contract(contract, (contract / "goal.md").read_bytes())

    def test_hook_records_input_when_own_metadata_cannot_be_decoded(self):
        contract = self.open_goal("release")
        metadata = contract / "goal.md"
        metadata.write_bytes(b'target: "\xff"\nsession_id: "session-main"\nclaude_pid: "123"\n')
        before = self.files()
        result = self.run_goal("hook-prompt", session=None, pid=None,
                               stdin=json.dumps({"session_id": self.session, "prompt": "逐字\r\n保留"}))
        quote = contract / "quotes" / "1.md"
        self.assert_hook_error(result, "hook-prompt", message=str(metadata),
                               record=f"这次输入已记为原话 1（{quote}）。")
        before[str(quote.relative_to(self.root))] = "逐字\r\n保留".encode("utf-8")
        self.assertEqual(self.files(), before)

    def test_hooks_record_input_when_task_directories_are_missing(self):
        original_root = self.root
        for missing in ("tasks", "done"):
            for command, fields, text in (
                ("hook-prompt", {"prompt": "这条用户输入应保留\r\n"}, "这条用户输入应保留\r\n"),
                ("hook-answer", {"tool_name": "AskUserQuestion", "tool_input": {}, "tool_response": "继续"},
                 '{\n  "tool_input": {},\n  "tool_response": "继续"\n}'),
            ):
                with self.subTest(missing=missing, command=command):
                    self.root = original_root / f"{missing}-{command}"
                    self.root.mkdir()
                    contract = self.open_goal("release")
                    (contract / missing).rmdir()
                    before = self.files()
                    result = self.run_goal(command, session=None, pid=None,
                                           stdin=json.dumps({"session_id": self.session, **fields}))
                    quote = contract / "quotes" / "1.md"
                    context = self.assert_hook_error(result, command, message="FileNotFoundError:",
                                                     record=f"这次输入已记为原话 1（{quote}）。")
                    self.assertIn(str(contract / missing), context)
                    before[str(quote.relative_to(self.root))] = text.encode("utf-8")
                    self.assertEqual(self.files(), before, "事项目录读不出时也只新增原话")
                    self.assertFalse((contract / missing).exists())

    def test_unreadable_contract_hooks_stage_the_original_input(self):
        original_root = self.root
        for problem in ("missing-quotes", "invalid-quote", "missing-links", "invalid-links"):
            for command in ("hook-prompt", "hook-answer"):
                with self.subTest(problem=problem, command=command):
                    self.root = original_root / f"stage-{problem}-{command}"
                    self.root.mkdir()
                    contract = self.open_goal("release")
                    bad_path = self.make_contract_file_unreadable(contract, problem)
                    quote_files_before = {
                        path.name: path.read_bytes() for path in (contract / "quotes").glob("*")
                    } if (contract / "quotes").exists() else None
                    fields = ({"prompt": "损坏期间也不能丢"} if command == "hook-prompt" else
                              {"tool_name": "AskUserQuestion", "tool_input": {"question": "继续吗？"},
                               "tool_response": "继续"})
                    result = self.run_goal(
                        command, session=None, pid=None,
                        stdin=json.dumps({"session_id": self.session, **fields}),
                    )
                    saved = self.inbox / "1.md"
                    context = self.assert_hook_error(
                        result, command, message=str(bad_path),
                        record="这次输入已暂存，修好契约后按原序并入。",
                    )
                    expected = (fields["prompt"] if command == "hook-prompt" else
                                json.dumps({"tool_input": fields["tool_input"],
                                            "tool_response": fields["tool_response"]},
                                           ensure_ascii=False, indent=2))
                    self.assertEqual(saved.read_bytes(), expected.encode("utf-8"))
                    self.assertIn(str(saved), context)
                    quote_files_after = {
                        path.name: path.read_bytes() for path in (contract / "quotes").glob("*")
                    } if (contract / "quotes").exists() else None
                    self.assertEqual(quote_files_after, quote_files_before)

    def test_check_merges_staged_inputs_once_in_order_before_checking(self):
        contract = self.open_goal("release")
        self.quote(contract, 2, "已处理的早期原话")
        self.quote(contract, 4, "另一条已处理原话")
        (contract / "links.md").write_text("2 不必跟进 已答\n4 不必跟进 已答\n")
        (contract / "links.md").write_bytes(b"\xff")
        for text in ("暂存的第一条", "暂存的第二条"):
            result = self.run_goal(
                "hook-prompt", session=None, pid=None,
                stdin=json.dumps({"session_id": self.session, "prompt": text}),
            )
            self.assertIn("已暂存", json.loads(result[1])["hookSpecificOutput"]["additionalContext"])

        (contract / "links.md").write_text("2 不必跟进 已答\n4 不必跟进 已答\n")
        first = self.command("check")
        second = self.command("check")
        for code, output, errors in (first, second):
            self.assertEqual(code, 1, output + errors)
            self.assertIn("原话 5 还没处理", errors)
            self.assertIn("原话 6 还没处理", errors)
        self.assertEqual((contract / "quotes" / "5.md").read_text(), "暂存的第一条")
        self.assertEqual((contract / "quotes" / "6.md").read_text(), "暂存的第二条")
        self.assertFalse(self.inbox.exists())
        self.assertEqual({path.name for path in (contract / "quotes").iterdir()},
                         {"2.md", "4.md", "5.md", "6.md"})

    def test_hook_keeps_complete_quote_pending_when_classification_write_fails(self):
        contract = self.open_goal("release")
        before = self.files()
        text = timer_prompt(contract)
        with self.readonly_directory(contract):
            result = self.run_goal("hook-prompt", session=None, pid=None,
                                   stdin=json.dumps({"session_id": self.session, "prompt": text}))
        quote = contract / "quotes" / "1.md"
        self.assert_hook_error(result, "hook-prompt", message="PermissionError:",
                               record=f"这次输入已记为原话 1（{quote}）。")
        before[str(quote.relative_to(self.root))] = text.encode("utf-8")
        self.assertEqual(self.files(), before)
        self.rejects("check", message="原话 1 还没处理")

    def test_hook_removes_incomplete_quote_after_real_utf8_write_failure(self):
        contract = self.open_goal("release")
        before = self.files()
        result = self.run_goal("hook-prompt", session=None, pid=None,
                               stdin=json.dumps({"session_id": self.session, "prompt": "\ud800"}))
        self.assert_hook_error(result, "hook-prompt", message="UnicodeEncodeError:",
                               record="这次输入没有记入契约。")
        self.assertEqual(self.files(), before)
        self.assertEqual(list((contract / "quotes").iterdir()), [])

    def test_hook_removes_partial_quote_on_keyboard_interrupt(self):
        contract = self.open_goal("release")
        quote = contract / "quotes" / "1.md"
        before = self.files()
        interruption = KeyboardInterrupt("模拟写入中断")
        real_open = Path.open
        def interrupt_quote_write(path, *arguments, **options):
            output = real_open(path, *arguments, **options)
            if path == quote and arguments == ("x",):
                write = output.write
                def write_partial_then_interrupt(text):
                    write(text[:2])
                    output.flush()
                    raise interruption
                output.write = write_partial_then_interrupt
            return output
        with mock.patch.object(Path, "open", new=interrupt_quote_write):
            with self.assertRaises(KeyboardInterrupt) as raised:
                self.run_goal("hook-prompt", session=None, pid=None,
                              stdin=json.dumps({"session_id": self.session, "prompt": "中断时也清理残缺文件"}))
        self.assertIs(raised.exception, interruption, "写入中断必须原样抛出")
        self.assertEqual(self.files(), before, "KeyboardInterrupt 后不能留下残缺原话")
        self.assertEqual(list((contract / "quotes").iterdir()), [])

    def test_hook_reports_incomplete_quote_when_cleanup_also_fails(self):
        contract = self.open_goal("release")
        quote = contract / "quotes" / "1.md"
        before = self.files()
        real_unlink = Path.unlink
        def cannot_remove_quote(path, *arguments, **options):
            if path == quote:
                raise PermissionError("模拟残缺原话删除失败")
            return real_unlink(path, *arguments, **options)
        with mock.patch.object(Path, "unlink", new=cannot_remove_quote):
            result = self.run_goal("hook-prompt", session=None, pid=None,
                                   stdin=json.dumps({"session_id": self.session, "prompt": "\ud800"}))
        context = self.assert_hook_error(result, "hook-prompt", message="UnicodeEncodeError:",
                                         record=f"这次输入的原话文件可能残缺（{quote}），先删掉它。")
        self.assertIn("PermissionError: 模拟残缺原话删除失败", context)
        before[str(quote.relative_to(self.root))] = b""
        self.assertEqual(self.files(), before)

    def test_hooks_report_unexpected_exceptions_before_creating_quotes(self):
        self.open_goal("release")
        for command in ("hook-prompt", "hook-answer"):
            with self.subTest(command=command):
                before = self.files()
                payload = {"session_id": self.session, "prompt": "原话尚未创建",
                           "tool_name": "AskUserQuestion", "tool_input": {}, "tool_response": "继续"}
                with mock.patch("capture_quotes.recording.find_contract",
                                side_effect=RuntimeError("模拟定位意外失败")):
                    try:
                        result = self.run_goal(command, session=None, pid=None, stdin=json.dumps(payload))
                    except RuntimeError as error:
                        self.fail(f"hook 应把意外异常放进上下文：{error}")
                self.assert_hook_error(result, command, message="RuntimeError: 模拟定位意外失败",
                                       record="这次输入没有记入契约。")
                self.assertEqual(self.files(), before)

    def test_concurrent_cli_hooks_allocate_unique_numbers_and_do_not_lose_links(self):
        contract = self.open_goal("release")
        notification = "<task-notification><task-id>j</task-id><status>done</status><summary>完成</summary></task-notification>"
        def invoke(index):
            return subprocess.run([sys.executable, "-B", str(SCRIPT_DIRECTORY / "goal.py"),
                                   "--root", str(self.root), "hook-prompt"],
                                  input=json.dumps({"session_id": self.session, "prompt_id": "shared", "prompt": notification}),
                                  text=True, capture_output=True, check=False)
        with ThreadPoolExecutor(max_workers=8) as executor:
            results = list(executor.map(invoke, range(20)))
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual({p.name for p in (contract / "quotes").iterdir()},
                         {f"{number}.md" for number in range(1, 21)})
        self.assertEqual(len((contract / "links.md").read_text().splitlines()), 20)
        self.succeeds("check")

    def test_open_refuses_malformed_inbox_before_creating_contract(self):
        inbox = self.inbox
        inbox.mkdir(parents=True)
        (inbox / "bad.md").write_text("坏文件名")
        self.rejects("open", "release", "交付新版本", message=str(inbox / "bad.md"))

    def contract_waiting_for_user(self):
        contract = self.open_goal("release")
        states = ("等用户：请确认交付日期", "等用户：请在方案中选一项")
        for number, state in enumerate(states, start=1):
            self.quote(contract, number, f"需要用户决定的要求 {number}")
            self.add_task(number)
            self.succeeds("update", f"T{number}", "--state", state)
        return contract, states

    def prompt(self, text):
        return self.run_goal(
            "hook-prompt", session=None, pid=None,
            stdin=json.dumps({"session_id": self.session, "prompt": text}, ensure_ascii=False),
        )

    def test_idle_exact_timer_is_blocked_without_recording_or_changing_links(self):
        contract, states = self.contract_waiting_for_user()
        before = self.files()

        code, output, errors = self.prompt(timer_prompt(contract))

        payload = json.loads(output)
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        self.assertEqual(output, json.dumps(payload, ensure_ascii=False) + "\n")
        self.assertEqual(set(payload), {"decision", "reason", "hookSpecificOutput"})
        self.assertEqual(payload["decision"], "block")
        reason = payload["reason"]
        self.assertIn("只剩等用户", reason)
        self.assertIn("跳过", reason)
        self.assertIn("没有叫起模型", reason)
        self.assertIn("回话后", reason)
        for number, state in enumerate(states, start=1):
            self.assertIn(f"T{number}", reason)
            self.assertIn(state, reason)
        self.assertEqual(payload["hookSpecificOutput"], {
            "hookEventName": "UserPromptSubmit", "suppressOriginalPrompt": True,
        })
        self.assertEqual(self.files(), before, "被拦下的提示不能新增原话或改 links.md")

    def test_idle_timer_is_recorded_when_an_open_task_is_in_progress(self):
        contract, _ = self.contract_waiting_for_user()
        self.succeeds("update", "T2", "--state", "在办")

        code, output, errors = self.prompt(timer_prompt(contract))

        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertEqual((contract / "quotes" / "3.md").read_text(), timer_prompt(contract))
        self.assertIn("3 不必跟进 自动：本契约定时提示", (contract / "links.md").read_text())

    def test_idle_timer_is_recorded_while_an_original_quote_is_pending(self):
        contract, _ = self.contract_waiting_for_user()
        self.quote(contract, 3, "这条用户原话尚未处理")

        code, output, errors = self.prompt(timer_prompt(contract))

        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertEqual((contract / "quotes" / "3.md").read_text(), "这条用户原话尚未处理")
        self.assertEqual((contract / "quotes" / "4.md").read_text(), timer_prompt(contract))
        self.assertIn("4 不必跟进 自动：本契约定时提示", (contract / "links.md").read_text())

    def test_idle_timer_merges_inbox_before_deciding_to_record_it(self):
        contract, _ = self.contract_waiting_for_user()
        self.inbox.mkdir(parents=True)
        (self.inbox / "1.md").write_text("用户新发来的要求")

        code, output, errors = self.prompt(timer_prompt(contract))

        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertFalse(self.inbox.exists())
        self.assertEqual((contract / "quotes" / "3.md").read_text(), "用户新发来的要求")
        self.assertEqual((contract / "quotes" / "4.md").read_text(), timer_prompt(contract))
        self.assertIn("4 不必跟进 自动：本契约定时提示", (contract / "links.md").read_text())

    def test_idle_timer_is_recorded_when_there_are_no_open_tasks(self):
        contract = self.open_goal("release")

        code, output, errors = self.prompt(timer_prompt(contract))

        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertEqual((contract / "quotes" / "1.md").read_text(), timer_prompt(contract))
        self.assertEqual((contract / "links.md").read_text(),
                         "1 不必跟进 自动：本契约定时提示\n")

    def test_idle_timer_on_corrupt_contract_is_kept_by_existing_hook_path(self):
        contract, _ = self.contract_waiting_for_user()
        (contract / "links.md").write_text("坏映射\n")

        result = self.prompt(timer_prompt(contract))

        context = self.assert_hook_error(
            result, "hook-prompt", message="关系格式错误：坏映射",
            record=f"这次输入已记为原话 3（{contract / 'quotes' / '3.md'}）。",
        )
        self.assertNotIn("\"decision\": \"block\"", result[1])
        self.assertIn("坏映射", context)
        self.assertEqual((contract / "quotes" / "3.md").read_text(), timer_prompt(contract))

    def test_idle_user_messages_and_background_notifications_are_not_blocked(self):
        contract, _ = self.contract_waiting_for_user()
        timer = timer_prompt(contract)
        notification = (
            "<task-notification><task-id>job-1</task-id><status>done</status>"
            "<summary>后台任务完成</summary></task-notification>"
        )

        for number, text in enumerate((timer + "\n", "前" + timer, notification), start=3):
            with self.subTest(text=text):
                code, output, errors = self.prompt(text)
                self.assertEqual((code, output, errors), (0, "", ""))
                self.assertEqual((contract / "quotes" / f"{number}.md").read_text(), text)
        self.assertIn("5 不必跟进 自动：完整后台任务通知", (contract / "links.md").read_text())

    def test_idle_timer_is_recorded_after_a_waiting_task_returns_to_work(self):
        contract, _ = self.contract_waiting_for_user()
        code, output, errors = self.prompt(timer_prompt(contract))
        self.assertEqual(code, 0)
        self.assertEqual(errors, "")
        self.assertEqual(json.loads(output)["decision"], "block")
        self.assertFalse((contract / "quotes" / "3.md").exists())

        self.succeeds("update", "T1", "--state", "在办")
        code, output, errors = self.prompt(timer_prompt(contract))

        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertEqual((contract / "quotes" / "3.md").read_text(), timer_prompt(contract))
        self.assertIn("3 不必跟进 自动：本契约定时提示", (contract / "links.md").read_text())

    def test_hook_answer_is_not_blocked_during_idle_wait(self):
        contract, _ = self.contract_waiting_for_user()
        payload = {"session_id": self.session, "tool_name": "AskUserQuestion",
                   "tool_input": {"question": "继续吗？"}, "tool_response": "继续"}

        code, output, errors = self.run_goal(
            "hook-answer", session=None, pid=None,
            stdin=json.dumps(payload, ensure_ascii=False),
        )

        self.assertEqual((code, output, errors), (0, "", ""))
        self.assertEqual(json.loads((contract / "quotes" / "3.md").read_text()), {
            "tool_input": payload["tool_input"], "tool_response": payload["tool_response"],
        })
