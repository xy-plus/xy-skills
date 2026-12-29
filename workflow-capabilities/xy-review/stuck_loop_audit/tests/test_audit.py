import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
import sys

AUDIT_DIRECTORY = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AUDIT_DIRECTORY))
from audit import main


def write_file(directory, name, content):
    path = os.path.join(directory, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as stream:
        stream.write(content)


class AuditTest(unittest.TestCase):
    def run_audit(self, root):
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = main(["audit.py", root])
        return code, output.getvalue().splitlines()

    def test_informal_loop_uses_maximum_round_number(self):
        with tempfile.TemporaryDirectory() as root:
            files = {
                "impl/report-round1.md": "",
                "impl/report-round3.md": "",
                "followup-keep-list/impl/report-round7.md": "",
                "short-loop/report-round2.md": "",
                "completed-loop/report-round4.md": "",
                "completed-loop/diagnosis.json": '{"diagnosis":"已复核","actions":["重想"]}',
                "invalid-diagnosis/report-round3.md": "",
                "invalid-diagnosis/diagnosis.json": '{"diagnosis":"已复核","actions":["无效动作"]}',
            }
            for path, content in files.items():
                write_file(root, path, content)

            code, problems = self.run_audit(root)

        self.assertEqual(code, 1)
        self.assertEqual(len(problems), 3, problems)
        self.assertTrue(any("impl" in problem and "report-round3" in problem for problem in problems), problems)
        self.assertTrue(any("followup-keep-list/impl" in problem and "report-round7" in problem
                            for problem in problems), problems)

    def test_usage_errors(self):
        with tempfile.TemporaryDirectory() as root:
            cases = ([], [os.path.join(root, "missing")])
            for arguments in cases:
                with self.subTest(arguments=arguments):
                    output = io.StringIO()
                    with contextlib.redirect_stdout(output):
                        code = main(["audit.py", *arguments])
                    self.assertEqual(code, 2)
                    self.assertIn("用法：audit.py <目录路径>", output.getvalue())
