"""Exercise actual command processes, including output pressure and cancellation."""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from uenv.worker.session import SandboxSession as Session


@unittest.skipUnless(os.name == "posix", "Runtime sessions use Linux process isolation")
class SessionTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.session = Session({}, self.directory.name)

    def tearDown(self):
        self.session.freeze_tools()
        self.directory.cleanup()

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
