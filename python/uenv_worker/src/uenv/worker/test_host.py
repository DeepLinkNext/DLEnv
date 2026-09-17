"""Platform-owned host for a scorer's bounded Backend test execution request."""

import time
import re
import tempfile
from pathlib import Path

from uenv.sdk.package_release import load_release

from .bootstrap import registry, settings
from .rpc import RpcError
from .session import SandboxSession


class TestHost:
    def __init__(self):
        self.settings = settings()
        self.registry = registry(self.settings)
        package = load_release(
            self.settings["package_directory"], self.settings["dataset_package"]
        )
        self.function = package.get("evaluation")
        if self.function is None:
            raise ValueError("DATASET_EVALUATION_NOT_DECLARED")
        self.session = SandboxSession({"session_id": "grading"}, "/workspace")
        self.request = None
        self.deadline = None

    def bind(self, peer):
        self.peer = peer
        return {"test.run": self.run, "host.close": self.close}

    def remaining_ms(self):
        remaining = int((self.deadline - time.monotonic()) * 1000)
        if remaining <= 0:
            raise TimeoutError("SCORER_TIMEOUT")
        return remaining

    def read_artifact(self, reference):
        self.remaining_ms()
        from uenv.sdk.artifact_io import read_artifact

        return read_artifact(self.peer, "test.read_artifact", reference)

    def run_program(self, *, argv, files, output_files=()):
        """Execute with explicitly supplied files; return requested files as bytes.

        Large inputs/results use the existing private scoring workspace. RPC
        carries file names only, while stdout/stderr remain bounded logs. Each
        program receives fresh copies, never the evaluator's private directory.
        Only the protected evaluator decides how output becomes a score.
        """
        self.remaining_ms()
        names = [*files, *output_files]
        if (len(files) > 16 or len(output_files) > 16
                or len(names) != len(set(names))
                or any(not isinstance(name, str) or name in (".", "..")
                       or re.fullmatch(r"[A-Za-z0-9._-]{1,128}", name) is None
                       for name in names)):
            raise ValueError("INVALID_GRADING_PROGRAM")
        # This directory is already isolated by Backend and charged to scoring
        # disk quota. It is removed on success, callback failure or timeout.
        with tempfile.TemporaryDirectory(prefix="program-transfer-", dir=self.session.workspace) as temporary:
            directory = Path(temporary)
            (directory / "inputs").mkdir(mode=0o700)
            (directory / "outputs").mkdir(mode=0o700)
            for name, content in files.items():
                if isinstance(content, str):
                    content = content.encode("utf-8")
                if not isinstance(content, bytes):
                    raise TypeError("GRADING_FILE_MUST_BE_TEXT_OR_BYTES")
                (directory / "inputs" / name).write_bytes(content)
            self.remaining_ms()
            result = self.peer.request("test.run_program", {
                "argv": argv, "transfer": directory.name,
                "input_files": list(files), "output_files": list(output_files),
            })
            self.remaining_ms()
            returned = result["output_files"]
            if (not isinstance(returned, list) or len(set(returned)) != len(returned)
                    or any(name not in output_files for name in returned)):
                raise ValueError("INVALID_GRADING_OUTPUT_FILES")
            result["output_files"] = {
                name: (directory / "outputs" / name).read_bytes() for name in returned
            }
            self.remaining_ms()
            return result

    @property
    def task(self):
        return self.settings["task"]

    def run(self, request):
        if self.request is not None:
            raise RpcError("TEST_EXECUTION_ALREADY_RUN")
        self.registry.validate("TestExecutionRequest", request)
        self.request = request
        self.deadline = time.monotonic() + request["remaining_timeout_ms"] / 1000
        result = self.function(request, self)
        self.remaining_ms()
        if not isinstance(result, dict) or "report" not in result:
            raise ValueError("TEST_EXECUTION_REPORT_REQUIRED")
        return result

    def close(self, params=None):
        self.session.freeze_tools()


def create():
    return TestHost()
