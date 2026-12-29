from contextlib import contextmanager
import ctypes
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


DELETE_SELF_SCRIPT = Path(__file__).resolve().parents[1] / "delete_self.py"
PR_SET_CHILD_SUBREAPER = 36
FAKE_CLAUDE_SOURCE = r'''import json
import os
import signal
import sys
import time

fake_claude_directory = os.environ["FAKE_CLAUDE_DIR"]
command_arguments = sys.argv[1:]


def write_marker(name, value):
    marker_path = os.path.join(fake_claude_directory, name)
    with open(marker_path, "w", encoding="utf-8") as marker_file:
        marker_file.write(value)


if command_arguments == ["agents", "--json"]:
    write_marker("agents.called", "")
    sys.stdout.write(os.environ["FAKE_AGENTS_OUTPUT"])
    sys.exit(0)

if command_arguments[:1] == ["rm"]:
    write_marker("rm.called", json.dumps(command_arguments))
    process_id = os.getpid()
    ancestor_process_ids = []
    while process_id > 1:
        process_stat = open(f"/proc/{process_id}/stat").read()
        process_id = int(process_stat.rsplit(")", 1)[1].split()[1])
        ancestor_process_ids.append(process_id)
    write_marker("ancestors", " ".join(map(str, ancestor_process_ids)))
    removal_mode = os.environ["FAKE_RM_MODE"]
    if removal_mode == "wait":
        deadline = time.monotonic() + 10
        continue_path = os.path.join(fake_claude_directory, "continue")
        while True:
            if os.path.exists(continue_path):
                break
            if time.monotonic() >= deadline:
                sys.exit(9)
            time.sleep(0.01)
    if removal_mode == "kill":
        os.kill(os.getppid(), signal.SIGKILL)
        sys.exit(0)
    sys.stdout.write(os.environ["FAKE_RM_OUTPUT"])
    sys.stdout.flush()
    if removal_mode == "wait":
        write_marker("done", "")
    sys.exit(int(os.environ["FAKE_RM_CODE"]))

write_marker("unexpected", "")
sys.exit(90)
'''


def child_process_ids(process_id):
    children_path = Path(f"/proc/{process_id}/task/{process_id}/children")
    try:
        return {int(value) for value in children_path.read_text().split()}
    except (OSError, ValueError):
        return set()


def process_descendants(root_process_id):
    descendant_process_ids = set()
    pending_process_ids = [root_process_id]
    while pending_process_ids:
        parent_process_id = pending_process_ids.pop()
        child_ids = child_process_ids(parent_process_id) - descendant_process_ids
        descendant_process_ids.update(child_ids)
        pending_process_ids.extend(child_ids)
    return descendant_process_ids


def current_child_process_ids():
    return child_process_ids(os.getpid())


def is_test_process_running(process_id, directory):
    marker = os.fsencode(f"FAKE_CLAUDE_DIR={directory}")
    try:
        environment = Path(f"/proc/{process_id}/environ").read_bytes()
    except OSError:
        return False
    return marker in environment.split(b"\0")


def stop_and_confirm_processes(process, directory, include_removal_processes):
    if include_removal_processes:
        candidate_ids = {
            int(path.name) for path in Path("/proc").iterdir() if path.name.isdigit()
        }
    else:
        candidate_ids = process_descendants(process.pid) | {process.pid}
    process_ids = {
        process_id
        for process_id in candidate_ids
        if is_test_process_running(process_id, directory)
    }
    for process_id in process_ids:
        if is_test_process_running(process_id, directory):
            try:
                os.kill(process_id, signal.SIGKILL)
            except ProcessLookupError:
                pass
    process.wait(timeout=3)
    for stream in (process.stdout, process.stderr):
        if stream:
            stream.close()
    deadline = time.monotonic() + 3
    live_process_ids = set()
    while time.monotonic() < deadline:
        live_process_ids = {
            process_id
            for process_id in process_ids
            if is_test_process_running(process_id, directory)
        }
        if not live_process_ids:
            break
        time.sleep(0.01)
    assert not live_process_ids, f"测试进程未退出：{sorted(live_process_ids)}"


class DeleteSelfTest(unittest.TestCase):
    def setUp(self):
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.directory = Path(temporary_directory.name)
        (self.directory / "bin").mkdir()
        self.fake_claude = self.directory / "bin/claude"
        interpreter = Path(sys.executable).resolve()
        self.fake_claude.write_text(
            f"#!{interpreter}\n" + FAKE_CLAUDE_SOURCE, encoding="utf-8"
        )
        self.fake_claude.chmod(0o755)
        self.test_path = f"{self.directory}/bin:/usr/bin:/bin"

    def start_delete_self(self, agent_rows, script_arguments, **settings):
        for marker_path in self.directory.iterdir():
            if marker_path.is_file() and marker_path != self.fake_claude:
                marker_path.unlink()
        environment = os.environ.copy()
        environment.update({
            "PATH": self.test_path,
            "FAKE_CLAUDE_DIR": str(self.directory),
            "FAKE_AGENTS_OUTPUT": json.dumps([] if agent_rows is None else agent_rows),
            "FAKE_RM_MODE": "normal",
            "FAKE_RM_OUTPUT": "removed\n",
            "FAKE_RM_CODE": "0",
        })
        environment.update({key: str(value) for key, value in settings.items()})
        self.assertEqual(
            shutil.which("claude", path=environment["PATH"]), str(self.fake_claude)
        )
        interpreter = str(Path(sys.executable).resolve())
        return subprocess.Popen(
            [interpreter, "-B", str(DELETE_SELF_SCRIPT), *script_arguments],
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )

    @contextmanager
    def delete_self_process(self, agent_rows, script_arguments, **settings):
        process = self.start_delete_self(agent_rows, script_arguments, **settings)
        try:
            yield process
        finally:
            stop_and_confirm_processes(process, self.directory, True)

    def run_delete_self(self, agent_rows, script_arguments, **settings):
        with self.delete_self_process(agent_rows, script_arguments, **settings) as process:
            stdout, stderr = process.communicate(timeout=8)
            return process.returncode, stdout, stderr

    def matching_agent_rows(self):
        return [{"kind": "background", "pid": os.getpid(), "id": "abc12345"}]

    def wait_for_marker(self, name, failure_message):
        marker = self.directory / name
        deadline = time.monotonic() + 4
        while not marker.exists():
            if time.monotonic() >= deadline:
                self.fail(failure_message)
            time.sleep(0.01)
        return marker

    def test_arguments_are_rejected_without_claude(self):
        return_code, stdout, stderr = self.run_delete_self(None, ("abc12345",))
        self.assertEqual(return_code, 2, stdout + stderr)
        self.assertFalse((self.directory / "agents.called").exists())

    def test_only_one_background_ancestor_is_accepted(self):
        cases = [
            ([{"kind": "background", "pid": 2_000_000_000, "id": "abc12345"}], {}),
            ([{"kind": "other", "pid": os.getpid(), "id": "abc12345"}], {}),
            ([
                {"kind": "background", "pid": os.getpid(), "id": "abc12345"},
                {"kind": "background", "pid": os.getppid(), "id": "def67890"},
            ], {}),
            (None, {"FAKE_AGENTS_OUTPUT": "not JSON"}),
        ]
        for agent_rows, settings in cases:
            return_code, stdout, stderr = self.run_delete_self(agent_rows, (), **settings)
            self.assertEqual(return_code, 2, stdout + stderr)
            self.assertFalse((self.directory / "rm.called").exists())

    def test_matching_session_runs_rm_after_detaching(self):
        session_process_id = os.getpid()
        return_code, stdout, stderr = self.run_delete_self(
            self.matching_agent_rows(), (), FAKE_RM_OUTPUT="removed abc12345\n"
        )
        self.assertEqual(return_code, 0, stdout + stderr)
        self.assertEqual((stdout, stderr), ("removed abc12345\n", ""))
        called_arguments = json.loads((self.directory / "rm.called").read_text())
        self.assertEqual(called_arguments, ["rm", "abc12345"])
        ancestor_process_ids = map(
            int, (self.directory / "ancestors").read_text().split()
        )
        self.assertNotIn(session_process_id, ancestor_process_ids)

    def test_detached_rm_survives_session_tree_exit(self):
        with self.delete_self_process(
            self.matching_agent_rows(),
            (),
            FAKE_RM_MODE="wait",
            FAKE_RM_OUTPUT="removed later\n",
        ) as process:
            self.wait_for_marker("rm.called", "假 claude rm 没启动")
            stop_and_confirm_processes(process, self.directory, False)
            (self.directory / "continue").touch()
            self.wait_for_marker("done", "会话退出杀掉了 claude rm")

    def test_session_subreaper_prevents_removal(self):
        libc = ctypes.CDLL(None, use_errno=True)
        libc.prctl.argtypes = [ctypes.c_int] + [ctypes.c_ulong] * 4
        libc.prctl.restype = ctypes.c_int
        previous_child_ids = current_child_process_ids()
        self.assertEqual(libc.prctl(PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0), 0)
        process = None
        try:
            with self.delete_self_process(self.matching_agent_rows(), ()) as process:
                stdout, stderr = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 1, stdout + stderr)
                self.assertIn(
                    "claude rm abc12345 没运行：删除进程被本会话里的进程收养，没能脱离进程树",
                    stderr,
                )
                self.assertFalse((self.directory / "rm.called").exists())
                adopted_process_ids = current_child_process_ids() - previous_child_ids
                adopted_process_ids.discard(process.pid)
                self.assertEqual(len(adopted_process_ids), 1)
        finally:
            try:
                new_child_ids = current_child_process_ids() - previous_child_ids
                if process is not None:
                    new_child_ids.discard(process.pid)
                for process_id in new_child_ids:
                    waited_process_id, _ = os.waitpid(process_id, 0)
                    self.assertEqual(waited_process_id, process_id)
            finally:
                self.assertEqual(
                    libc.prctl(PR_SET_CHILD_SUBREAPER, 0, 0, 0, 0), 0
                )

    def test_rm_failure_reports_output_and_exit_code(self):
        return_code, stdout, stderr = self.run_delete_self(
            self.matching_agent_rows(),
            (),
            FAKE_RM_OUTPUT="couldn't remove abc12345\n",
            FAKE_RM_CODE=1,
        )
        self.assertEqual(return_code, 1)
        self.assertEqual(stdout, "couldn't remove abc12345\n")
        self.assertIn("claude rm abc12345 没删成，退出码 1", stderr)

    def test_missing_result_has_no_exit_code(self):
        return_code, stdout, stderr = self.run_delete_self(
            self.matching_agent_rows(), (), FAKE_RM_MODE="kill"
        )
        self.assertEqual(return_code, 1)
        self.assertIn("claude rm abc12345 没送回结果，不知道删没删成", stderr)
        self.assertNotIn("退出码", stderr)


if __name__ == "__main__":
    unittest.main()
