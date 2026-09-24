"""Command host inside a Backend-owned scoring sandbox, without private score inputs."""
import os
import shutil
from pathlib import Path

from .bootstrap import settings
from .session import SandboxSession, environment_operation


class ScoringSandboxHost:
    def __init__(self, *, copy_task_workspace=False, workspace="/workspace", source="/tmp/uenv-candidate"):
        self.session = SandboxSession({"role": "scoring_sandbox"}, workspace)
        if copy_task_workspace:
            # The source is frozen and mounted read-only by Backend. Never follow
            # candidate symlinks or open special files while making the copy.
            for root, directories, files in os.walk(source, followlinks=False):
                for name in files:
                    p = Path(root) / name
                    if not p.is_symlink() and not p.is_file():
                        raise ValueError("UNSUPPORTED_SNAPSHOT_FILE")
            # The workspace mount belongs to Backend, not the sandbox UID.
            # Copy its contents without replacing the mount's ownership/mode.
            for entry in os.scandir(source):
                target = Path(workspace) / entry.name
                if entry.is_dir(follow_symlinks=False):
                    shutil.copytree(entry.path, target, symlinks=True)
                else:
                    shutil.copy2(entry.path, target, follow_symlinks=False)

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
    config = settings()
    return ScoringSandboxHost(copy_task_workspace=config["copy_task_workspace"])
