"""Platform-owned host for a scorer's bounded Backend test execution request."""

import time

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

    def run_program(self, *, argv, files):
        """Execute in a fresh Backend sandbox with only the supplied text files.

        stdout is untrusted program output. Only the dataset's protected
        evaluator decides how to compare it and produce a score.
        """
        self.remaining_ms()
        result = self.peer.request(
            "test.run_program", {"argv": argv, "files": files}
        )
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
