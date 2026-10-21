"""Public capabilities of an already prepared task workspace."""

import base64
import binascii
from pathlib import Path
from typing import BinaryIO, Protocol, TypedDict
from .public_types import ArtifactRef as ArtifactReference


class CommandResult(TypedDict):
    """A completed command; a nonzero exit code is not an API exception."""
    exit_code: int
    stdout: bytes
    stderr: bytes


class ArtifactStore(Protocol):
    """System-provided access to this task's public files, used by Environment.

    References are ordinary dictionaries returned by store/put/export methods.
    Do not construct storage URIs or grant access by knowing a file's digest.
    """
    def read_artifact(self, reference: ArtifactReference) -> bytes:
        """Read authorized file bytes; errors propagate to the task."""
        ...

    def copy_artifact(self, reference: ArtifactReference, output: BinaryIO) -> None:
        """Stream to an already-open binary file in the task workspace."""
        ...

    def put_bytes(self, content: bytes, media_type: str) -> ArtifactReference:
        """Save public bytes and return their immutable reference."""
        ...


# Shared author-facing rules; transport adapters enforce the same file limits.
FILE_LIMIT = 64 * 1024 * 1024
CHUNK_SIZE = 256 * 1024


def validate_command(argv, timeout_ms):
    if not isinstance(argv, list) or not argv or any(not isinstance(v, str) or not v for v in argv):
        raise TypeError("WORKSPACE_COMMAND_REQUIRES_ARGV")
    if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms <= 0):
        raise ValueError("WORKSPACE_COMMAND_TIMEOUT_INVALID")


def validate_content(content):
    if not isinstance(content, bytes):
        raise TypeError("WORKSPACE_CONTENT_REQUIRES_BYTES")
    if len(content) > FILE_LIMIT:
        raise ValueError("WORKSPACE_FILE_LIMIT")


class Workspace(Protocol):
    """Files and commands in one isolated directory, owned by UEnv.

    Paths are relative to root; absolute paths must stay inside root. File
    operations reject links. Parent directories must exist. Reads, writes and
    exports accept regular files up to 64 MiB. Command output is limited to
    1 MiB combined; nonzero exits are returned, not raised.
    """
    root: Path
    def read_file(self, path: str) -> bytes: ...
    def write_file(self, path: str, content: bytes) -> None: ...
    def run(self, argv: list[str], timeout_ms: int | None = None, *, cwd: str = ".") -> CommandResult: ...
    def export_file(self, path: str, *, media_type: str = "application/octet-stream") -> ArtifactReference: ...


class ScoringBinding(TypedDict):
    """One task-owned scoring directory exposed at an image-local path."""
    source: str
    destination: str


class RemoteWorkspace(Workspace):
    """Lazy scoring workspace; Worker owns the default, authors scope additional ones."""
    root = Path("/workspace")
    _chunk_size = CHUNK_SIZE
    _file_limit = FILE_LIMIT

    def __init__(self, request):
        self._request = request
        self._session_id = None
        self._entered = False
        self._active = False

    def __enter__(self):
        if self._entered:
            raise RuntimeError("SCORING_SANDBOX_ALREADY_USED")
        self._entered = True
        self._active = True
        return self

    def _call(self, operation, **params):
        if not self._active:
            raise RuntimeError("SCORING_SANDBOX_NOT_ACTIVE")
        if self._session_id is None:
            self._session_id = self._request("open")["session_id"]
        from .errors import RpcError
        try:
            return self._request(operation, session_id=self._session_id, **params)
        except RpcError as error:
            if error.code == "SCORING_FILE_NOT_FOUND":
                raise FileNotFoundError(params.get("path")) from error
            if error.code in {"WORKSPACE_FILE_LIMIT", "WORKSPACE_PATH_OUTSIDE_ROOT", "WORKSPACE_REGULAR_FILE_REQUIRED"}:
                raise ValueError(error.code) from error
            raise

    def run(self, argv: list[str], timeout_ms: int | None = None, *, cwd: str = ".") -> CommandResult:
        validate_command(argv, timeout_ms)
        result = self._call("run", argv=argv, cwd=cwd, timeout_ms=timeout_ms)
        return {"exit_code": result["exit_code"], "stdout": bytes(result["stdout"]), "stderr": bytes(result["stderr"])}

    def configure_bindings(self, bindings: list[ScoringBinding]) -> None:
        """Bind only directories in this scoring workspace, never host paths.

        Worker replaces the command role while retaining this session's files,
        admitted resources and deadline. Reserved runtime paths cannot be hidden.
        """
        if not isinstance(bindings, list) or not bindings or len(bindings) > 16:
            raise ValueError("SCORING_BINDINGS_INVALID")
        for binding in bindings:
            if not isinstance(binding, dict) or set(binding) != {"source", "destination"}:
                raise ValueError("SCORING_BINDINGS_INVALID")
            if any(not isinstance(binding[key], str) or not binding[key] for key in binding):
                raise ValueError("SCORING_BINDINGS_INVALID")
        self._call("configure_bindings", bindings=bindings)

    def write_file(self, path: str, content: bytes) -> None:
        validate_content(content)
        for offset in range(0, max(1, len(content)), self._chunk_size):
            self._call("write", path=str(path), offset=offset, content=base64.b64encode(content[offset:offset + self._chunk_size]).decode("ascii"))

    def read_file(self, path: str) -> bytes:
        content = bytearray()
        while True:
            result = self._call("read", path=str(path), offset=len(content))
            encoded = result["content"]
            if not isinstance(encoded, str):
                raise ValueError("WORKSPACE_CHUNK_ENCODING_INVALID")
            if len(encoded) > ((self._chunk_size + 2) // 3) * 4:
                raise ValueError("WORKSPACE_FILE_LIMIT")
            try:
                chunk = base64.b64decode(encoded, validate=True)
            except (ValueError, binascii.Error) as error:
                raise ValueError("WORKSPACE_CHUNK_ENCODING_INVALID") from error
            if base64.b64encode(chunk).decode("ascii") != encoded:
                raise ValueError("WORKSPACE_CHUNK_ENCODING_INVALID")
            if len(chunk) > self._chunk_size or len(content) + len(chunk) > self._file_limit:
                raise ValueError("WORKSPACE_FILE_LIMIT")
            content.extend(chunk)
            if len(chunk) < self._chunk_size:
                return bytes(content)

    def export_file(self, path: str, *, media_type: str = "application/octet-stream") -> ArtifactReference:
        if not isinstance(media_type, str) or not media_type or len(media_type) > 256:
            raise ValueError("WORKSPACE_MEDIA_TYPE_INVALID")
        return self._call("export", path=str(path), media_type=media_type)

    def __exit__(self, exc_type, exc, traceback):
        try:
            if self._session_id is not None:
                self._call("close")
        except Exception:
            # Preserve the original failure. Worker teardown is the final cleanup
            # owner even if timeout/cancellation makes a close callback impossible.
            if exc_type is None:
                raise
        finally:
            self._session_id = None
            self._active = False
        return False


def export_git_patch(workspace: Workspace, *, cwd: str, base: str = "HEAD",
                     include_untracked: bool = False, timeout_ms: int | None = None):
    """Export exact Git patch bytes through the workspace file capability.

    Finalization may stage untracked files; explicit tool exports preserve the
    index by default. The caller supplies an immutable base for benchmark tasks.
    Command errors and the file size limit propagate, never truncate a patch.
    """
    import re
    from uuid import uuid4
    if base != "HEAD" and not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("GIT_PATCH_REQUIRES_EXACT_BASE")
    git = ["git", "-c", "safe.directory=*", "-c", "core.hooksPath=/dev/null"]
    def run(args):
        result = workspace.run(git + args, timeout_ms, cwd=cwd)
        if result["exit_code"]:
            from .errors import RpcError
            raise RpcError("GIT_DIFF_EXPORT_FAILED")
    if include_untracked:
        run(["add", "-A", "--", "."])
    path = ".uenv-patch-" + uuid4().hex
    absolute = str(workspace.root / path)
    exported = False
    try:
        run(["diff", "--no-ext-diff", "--no-textconv", "--binary", "--no-color",
             "--src-prefix=a/", "--dst-prefix=b/", "--output=" + absolute, base, "--"])
        try:
            artifact = workspace.export_file(path, media_type="text/x-diff")
        except ValueError as error:
            if error.args == ("WORKSPACE_FILE_LIMIT",):
                from .errors import RpcError
                raise RpcError("WORKSPACE_FILE_LIMIT") from error
            raise
        exported = True
        return artifact
    finally:
        # Only this invocation's generated output, outside the source repository.
        try:
            cleaned = workspace.run(["rm", "-f", "--", absolute], timeout_ms)
            if cleaned["exit_code"]:
                raise RuntimeError("GIT_DIFF_TEMP_CLEANUP_FAILED")
        except Exception:
            # Do not replace the export failure with a secondary timeout.
            # The episode cleanup owns any residue in a failed workspace.
            if exported:
                raise
