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

from uenv.sdk.workspace import Workspace, FILE_LIMIT, validate_command, validate_content

# Bound combined command output before it reaches RPC or the model context.
_COMMAND_OUTPUT_LIMIT = 1024 * 1024

# 每次生命周期调用都有独立预算，不把截止时间固定在环境实例上。
# ContextVar 隔离并发调用；离开 reset 后不会把过期预算留给后续工具或清理。
_environment_deadline = ContextVar("environment_deadline", default=None)
_finalizing_session = ContextVar("finalizing_session", default=None)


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


class SandboxSession(Workspace):
    def __init__(self, identity, workspace, artifacts=None):
        self.identity = deepcopy(identity)
        self.root = Path(workspace).resolve(strict=True)
        self._lock = threading.RLock()
        self._artifacts = artifacts
        self._frozen = False
        self._processes = set()

    def _path(self, path):
        value = Path(path)
        target = (self.root / value).resolve()
        if not target.is_relative_to(self.root):
            raise ValueError("SESSION_PATH_OUTSIDE_WORKSPACE")
        return target

    def _file_path(self, path):
        value = Path(path)
        if value.is_absolute():
            try:
                value = value.relative_to(self.root)
            except ValueError:
                raise ValueError("WORKSPACE_PATH_OUTSIDE_ROOT") from None
        if not value.parts or ".." in value.parts:
            raise ValueError("WORKSPACE_PATH_OUTSIDE_ROOT")
        target = self.root
        for part in value.parts:
            target /= part
            if target.is_symlink():
                raise ValueError("WORKSPACE_FILE_LINK_NOT_ALLOWED")
        if target.exists():
            info = target.stat()
            # Let ToolHost return its existing safe directory-input feedback.
            # Special files and hard links still fail closed below.
            if target.is_dir():
                raise IsADirectoryError("WORKSPACE_EXPECTED_FILE")
            if not target.is_file() or info.st_nlink != 1:
                raise ValueError("WORKSPACE_REGULAR_FILE_REQUIRED")
            if info.st_size > FILE_LIMIT:
                raise ValueError("WORKSPACE_FILE_LIMIT")
        return target

    def read_file(self, path):
        with self._lock:
            _check_environment_deadline()
            with self._file_path(path).open("rb") as source:
                content = source.read(FILE_LIMIT + 1)
            validate_content(content)
            return content

    def write_file(self, path, content):
        validate_content(content)
        with self._lock:
            _check_environment_deadline()
            if self._frozen and _finalizing_session.get() is not self:
                raise RuntimeError("TOOLS_FROZEN")
            self._file_path(path).write_bytes(content)

    def export_file(self, path, *, media_type="application/octet-stream"):
        if not isinstance(media_type, str) or not media_type or len(media_type) > 256:
            raise ValueError("WORKSPACE_MEDIA_TYPE_INVALID")
        if self._artifacts is None:
            raise RuntimeError("WORKSPACE_ARTIFACT_STORE_UNAVAILABLE")
        return self._artifacts.put_bytes(self.read_file(path), media_type)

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
        validate_command(argv, timeout_ms)
        operation_deadline = _check_environment_deadline()
        if timeout_ms is None and operation_deadline is None:
            raise ValueError("SESSION_COMMAND_TIMEOUT_REQUIRED")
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
            if self._frozen and _finalizing_session.get() is not self:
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

    @contextmanager
    def finalization_operation(self, timeout_ms):
        """Grant only this lifecycle call access after shared tools are frozen.

        ToolHost has stopped tool dispatch and native writers. Keep the shared
        session frozen for all other contexts while Environment exports it.
        """
        self.freeze_tools()
        with environment_operation(timeout_ms):
            token = _finalizing_session.set(self)
            try:
                yield
            finally:
                try:
                    self.freeze_tools()
                finally:
                    _finalizing_session.reset(token)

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
        from uuid import uuid4
        from uenv.sdk.workspace import CHUNK_SIZE
        validate_content(content)
        identifier = uuid4().hex
        result = None
        for offset in range(0, max(1, len(content)), CHUNK_SIZE):
            _check_environment_deadline()
            result = self.peer.request("file.write_artifact", {
                "upload_id": identifier, "offset": offset, "size_bytes": len(content),
                "content": list(content[offset:offset + CHUNK_SIZE]), "media_type": media_type,
            })
        return result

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
