"""Exercise actual command processes, including output pressure and cancellation."""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from uenv.worker.session import SandboxSession as Session
from uenv.worker.session import environment_operation


@unittest.skipUnless(os.name == "posix", "Runtime sessions use Linux process isolation")
class SessionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.session = Session({}, self.directory.name)

    def tearDown(self):
        self.session.freeze_tools()
        self.directory.cleanup()

    def test_finalization_keeps_other_contexts_and_later_tools_frozen(self):
        self.session.freeze_tools()
        errors = []
        def late_tool():
            try:
                self.session.write_file("late", b"forbidden")
            except RuntimeError as error:
                errors.append(str(error))
        with self.session.finalization_operation(3000):
            thread = threading.Thread(target=late_tool)
            thread.start(); thread.join()
            self.session.write_file("snapshot", b"exact \n")
            result = self.session.run([sys.executable, "-c", "print('finalized')"])
            self.assertEqual(result["stdout"], b"finalized\n")
            other = Session({}, self.directory.name)
            other.freeze_tools()
            with self.assertRaisesRegex(RuntimeError, "TOOLS_FROZEN"):
                other.write_file("other", b"forbidden")
        self.assertEqual(errors, ["TOOLS_FROZEN"])
        self.assertFalse((Path(self.directory.name) / "late").exists())
        self.assertEqual(self.session.read_file("snapshot"), b"exact \n")
        with self.assertRaisesRegex(RuntimeError, "TOOLS_FROZEN"):
            self.session.run([sys.executable, "-c", "pass"], 1000)

    def test_failed_finalization_does_not_reopen_shared_tools(self):
        with self.assertRaisesRegex(RuntimeError, "EXPORT_FAILED"):
            with self.session.finalization_operation(1000):
                raise RuntimeError("EXPORT_FAILED")
        with self.assertRaisesRegex(RuntimeError, "TOOLS_FROZEN"):
            self.session.write_file("late", b"forbidden")

    def test_commands_share_budget_and_cannot_extend_it(self):
        with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
            with environment_operation(150):
                with self.assertRaises(subprocess.TimeoutExpired):
                    self.session.run([sys.executable, "-c", "import time; time.sleep(5)"], 10000)
        self.assertEqual(self.session._processes, set())
        # An omitted command timeout uses the lifecycle budget.
        with environment_operation(2000):
            result = self.session.run([sys.executable, "-c", "print('ok')"])
        self.assertEqual(result["stdout"], b"ok\n")
        with self.assertRaisesRegex(ValueError, "SESSION_COMMAND_TIMEOUT_REQUIRED"):
            self.session.run([sys.executable, "-c", "pass"])

    def test_expired_budget_rejects_next_command_and_file_write(self):
        clock = [100.0]
        with patch("uenv.worker.session.time.monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
                with environment_operation(1000):
                    self.session.write_file("first", b"ok")
                    clock[0] += 2
                    with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
                        self.session.write_file("late", b"bad")
                    with patch("uenv.worker.session.subprocess.Popen") as launch:
                        with self.assertRaisesRegex(TimeoutError, "EPISODE_TIMEOUT"):
                            self.session.run([sys.executable, "-c", "pass"], 10000)
                        launch.assert_not_called()
        self.assertFalse((Path(self.directory.name) / "late").exists())
        self.session.write_file("after", b"new operation")

    def test_collects_both_streams_without_pipe_deadlock(self):
        result = self.session.run(
            [
                sys.executable,
                "-c",
                "import os; os.write(1,b'x'*200000); os.write(2,b'y'*200000)",
            ],
            3000,
        )
        self.assertEqual(
            result, {"exit_code": 0, "stdout": b"x" * 200000, "stderr": b"y" * 200000}
        )

    def test_unbounded_output_fails_and_cleans_the_command(self):
        with self.assertRaisesRegex(RuntimeError, "SESSION_COMMAND_OUTPUT_LIMIT"):
            self.session.run(
                [sys.executable, "-c", "import os\nwhile True: os.write(1,b'x'*65536)"],
                3000,
            )
        self.assertEqual(self.session._processes, set())

    def test_descendant_keeping_pipe_open_does_not_bypass_deadline(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            self.session.run(
                [
                    sys.executable,
                    "-c",
                    "import subprocess,sys; subprocess.Popen([sys.executable,'-c','import time; time.sleep(30)'])",
                ],
                150,
            )
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(self.session._processes, set())

    def test_freeze_interrupts_inflight_command_and_rejects_new_writes(self):
        entered = Path(self.directory.name) / "entered"
        failures = []

        def execute():
            try:
                self.session.run(
                    [
                        sys.executable,
                        "-c",
                        "from pathlib import Path; import time; Path('entered').touch(); time.sleep(30)",
                    ],
                    30000,
                )
            except BaseException as exc:
                failures.append(exc)

        thread = threading.Thread(target=execute)
        thread.start()
        deadline = time.monotonic() + 3
        while not entered.exists() and time.monotonic() < deadline:
            time.sleep(0.005)
        self.assertTrue(entered.exists())
        self.session.freeze_tools()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(failures, [])
        with self.assertRaisesRegex(RuntimeError, "TOOLS_FROZEN"):
            self.session.run([sys.executable, "-c", "pass"], 1000)
        with self.assertRaisesRegex(RuntimeError, "TOOLS_FROZEN"):
            self.session.write_file("x", b"x")


if __name__ == "__main__":
    unittest.main()
