"""Command host inside a Backend-owned scoring sandbox, without private score inputs."""
import os
import shutil
from pathlib import Path

from .bootstrap import settings
from .session import SandboxSession, environment_operation


class ScoringSandboxHost:
    def __init__(self, *, workspace="/workspace"):
        self.session = SandboxSession({"role": "scoring_sandbox"}, workspace)

    def bind(self, peer):
        return {"sandbox.ready": lambda params: {}, "sandbox.run": self.run, "host.close": self.close}

    def run(self, params):
        with environment_operation(params["remaining_timeout_ms"]):
            result = self.session.run(params["argv"], params.get("timeout_ms"), cwd=params["cwd"])
        # Byte arrays preserve non-UTF-8 output at the private JSON RPC boundary.
        return {"exit_code": result["exit_code"], "stdout": list(result["stdout"]), "stderr": list(result["stderr"])}

    def close(self, params=None):
        self.session.freeze_tools()


def create():
    return ScoringSandboxHost()
