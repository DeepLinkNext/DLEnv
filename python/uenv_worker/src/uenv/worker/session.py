"""Operations inside an already isolated Backend session.

This class does not create an OS sandbox. The platform launcher must start its
process in the selected Backend before injecting the session into Environment.
"""

import os
import selectors
import signal
import subprocess
import threading
import time
from copy import deepcopy
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from uenv.sdk.session import Session

# Bound combined command output before it reaches RPC or the model context.
_COMMAND_OUTPUT_LIMIT = 1024 * 1024

# 每次生命周期调用都有独立预算，不把截止时间固定在环境实例上。
# ContextVar 隔离并发调用；离开 reset 后不会把过期预算留给后续工具或清理。
_environment_deadline = ContextVar("environment_deadline", default=None)


def _check_environment_deadline():
    deadline = _environment_deadline.get()
    if deadline is not None and time.monotonic() >= deadline:
        raise TimeoutError("EPISODE_TIMEOUT")
    return deadline


@contextmanager
def environment_operation(timeout_ms):
    """Worker-only lifecycle budget; Rust RPC still owns cancellation/isolation."""
    if type(timeout_ms) is not int or timeout_ms <= 0:
        raise TimeoutError("EPISODE_TIMEOUT")
    deadline = time.monotonic() + timeout_ms / 1000
    parent = _environment_deadline.get()
    token = _environment_deadline.set(min(parent, deadline) if parent is not None else deadline)
    try:
        _check_environment_deadline()
        yield
        _check_environment_deadline()
    finally:
        _environment_deadline.reset(token)


class SandboxSession(Session):
    def __init__(self, identity, workspace):
        self.identity = deepcopy(identity)
        self.workspace = Path(workspace).resolve(strict=True)
        self._lock = threading.RLock()
        self._frozen = False
        self._processes = set()

    def _path(self, path):
        value = Path(path)
        target = (self.workspace / value).resolve()
        if not target.is_relative_to(self.workspace):
            raise ValueError("SESSION_PATH_OUTSIDE_WORKSPACE")
        return target

    def read_file(self, path):
        with self._lock:
            _check_environment_deadline()
            with self._path(path).open("rb") as source:
                content = source.read(_COMMAND_OUTPUT_LIMIT + 1)
            if len(content) > _COMMAND_OUTPUT_LIMIT:
                raise ValueError("SESSION_FILE_READ_LIMIT")
            return content

    def write_file(self, path, content):
        with self._lock:
            _check_environment_deadline()
            if self._frozen:
                raise RuntimeError("TOOLS_FROZEN")
            self._path(path).write_bytes(content)

    @staticmethod
    def _stop(process):
        if os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        elif process.poll() is None:
            process.kill()
        process.wait()

    def run(self, argv, timeout_ms=None, *, cwd="."):
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(v, str) for v in argv)
        ):
            raise TypeError("SESSION_COMMAND_REQUIRES_ARGV")
        operation_deadline = _check_environment_deadline()
        if timeout_ms is None and operation_deadline is None:
            raise ValueError("SESSION_COMMAND_TIMEOUT_REQUIRED")
        if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms <= 0):
            raise TimeoutError("SESSION_COMMAND_TIMEOUT")
        now = time.monotonic()
        deadline = operation_deadline if timeout_ms is None else now + timeout_ms / 1000
        if operation_deadline is not None:
            deadline = min(deadline, operation_deadline)
        timeout_seconds = max(0, deadline - now)
        with self._lock:
            # Waiting for another operation's lock consumes the same budget.
            _check_environment_deadline()
            if time.monotonic() >= deadline:
                raise TimeoutError("SESSION_COMMAND_TIMEOUT")
            if self._frozen:
                raise RuntimeError("TOOLS_FROZEN")
            # These belong to role bootstrap/transport, not task commands.
            # Keep the image's ordinary PATH/PYTHONPATH and installed libraries.
            environment = {
                key: value
                for key, value in os.environ.items()
                if key not in {"UENV_BOOTSTRAP", "UENV_MODEL_CREDENTIALS"}
            }
            process = subprocess.Popen(
                argv,
                env=environment,
                cwd=self._path(cwd),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=os.name == "posix",
            )
            self._processes.add(process)
        stdout, stderr = bytearray(), bytearray()
        try:
            # Drain both pipes incrementally. communicate() buffers arbitrary
            # output and can exhaust the Environment process before RPC limits.
            with selectors.DefaultSelector() as ready:
                for stream, output in (
                    (process.stdout, stdout),
                    (process.stderr, stderr),
                ):
                    os.set_blocking(stream.fileno(), False)
                    ready.register(stream, selectors.EVENT_READ, output)
                while ready.get_map() or process.poll() is None:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired(argv, timeout_seconds)
                    if not ready.get_map():
                        process.wait(timeout=remaining)
                        break
                    for key, _ in ready.select(min(remaining, 0.05)):
                        try:
                            chunk = os.read(key.fileobj.fileno(), 65536)
                        except BlockingIOError:
                            continue
                        if not chunk:
                            ready.unregister(key.fileobj)
                            continue
                        if (
                            len(stdout) + len(stderr) + len(chunk)
                            > _COMMAND_OUTPUT_LIMIT
                        ):
                            raise RuntimeError("SESSION_COMMAND_OUTPUT_LIMIT")
                        key.data.extend(chunk)
            return {
                "exit_code": process.wait(timeout=max(0, deadline - time.monotonic())),
                "stdout": bytes(stdout),
                "stderr": bytes(stderr),
            }
        finally:
            with self._lock:
                if process in self._processes:
                    self._stop(process)
                    self._processes.discard(process)
            process.stdout.close()
            process.stderr.close()

    def freeze_tools(self):
        with self._lock:
            self._frozen = True
            for process in tuple(self._processes):
                self._stop(process)
            self._processes.clear()


class RpcFileStore:
    """Task-bound reads and writes; no access to private scoring objects."""

    def __init__(self, peer):
        self.peer = peer

    def put_bytes(self, content, media_type):
        _check_environment_deadline()
        return self.peer.request(
            "file.write_artifact", {"content": list(content), "media_type": media_type}
        )

    def read_artifact(self, reference):
        _check_environment_deadline()
        from uenv.sdk.artifact_io import read_artifact

        return read_artifact(self.peer, "file.read_artifact", reference)

    def copy_artifact(self, reference, output):
        """Stream into an already-open file in the caller's isolated workspace."""
        from uenv.sdk.artifact_io import artifact_chunks

        for chunk in artifact_chunks(self.peer, "file.read_artifact", reference):
            _check_environment_deadline()
            output.write(chunk)
