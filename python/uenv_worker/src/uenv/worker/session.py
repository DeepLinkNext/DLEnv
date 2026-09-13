"""Operations inside an already isolated Backend session.

This class does not create an OS sandbox. The platform launcher must start its
process in the selected Backend before passing it to EnvironmentContext.
"""

import os
import selectors
import signal
import subprocess
import threading
import time
from copy import deepcopy
from pathlib import Path

from uenv.sdk.session import Session

# Bound combined command output before it reaches RPC or the model context.
_COMMAND_OUTPUT_LIMIT = 1024 * 1024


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
            with self._path(path).open("rb") as source:
                content = source.read(_COMMAND_OUTPUT_LIMIT + 1)
            if len(content) > _COMMAND_OUTPUT_LIMIT:
                raise ValueError("SESSION_FILE_READ_LIMIT")
            return content

    def write_file(self, path, content):
        with self._lock:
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

    def run(self, argv, timeout_ms, *, cwd="."):
        if (
            not isinstance(argv, list)
            or not argv
            or not all(isinstance(v, str) for v in argv)
        ):
            raise TypeError("SESSION_COMMAND_REQUIRES_ARGV")
        if timeout_ms <= 0:
            raise TimeoutError("SESSION_COMMAND_TIMEOUT")
        deadline = time.monotonic() + timeout_ms / 1000
        with self._lock:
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
                        raise subprocess.TimeoutExpired(argv, timeout_ms / 1000)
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
        return self.peer.request(
            "file.write_artifact", {"content": list(content), "media_type": media_type}
        )

    def read_artifact(self, reference):
        from uenv.sdk.artifact_io import read_artifact

        return read_artifact(self.peer, "file.read_artifact", reference)

    def copy_artifact(self, reference, output):
        """Stream into an already-open file in the caller's isolated workspace."""
        from uenv.sdk.artifact_io import artifact_chunks

        for chunk in artifact_chunks(self.peer, "file.read_artifact", reference):
            output.write(chunk)
