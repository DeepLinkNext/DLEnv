"""Public capabilities of an already prepared task workspace."""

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


class Session(Protocol):
    # Environment 作者通过 self.session 使用本接口。
    # Protocol 描述系统已经提供的方法，不要求每个数据集再实现一个 Session 子类。
    # 当前 Worker 的具体实现是 SandboxSession，运行在 Backend 已准备好的环境内。

    # 当前执行会话的系统标识字典，用于关联会话；不是数据集配置，也不供作者修改。
    identity: dict
    # 本次任务工作区的绝对路径。下面的方法将相对路径解释为此目录下的路径，
    # 绝对路径也必须位于该工作区内；不能用 ../ 访问工作区外的文件。
    workspace: Path

    # 读取工作区文件，返回 bytes；读取文本时按其编码 decode，例如 decode("utf-8")。
    # 当前实现限制单次读取大小；大归档宜使用 self.artifacts.copy_artifact。
    def read_file(self, path: str) -> bytes: ...
    # 将 bytes 写入工作区文件；覆盖已有内容，父目录需事先存在，不接受字符串代替字节。
    def write_file(self, path: str, content: bytes) -> None: ...
    # 执行一条命令，例如 run(["git", "status"], 1000, cwd="repo")。
    # argv 是“程序名 + 参数”的字符串列表，不会自动按 Shell 命令解析。
    # 生命周期方法中省略 timeout_ms，系统自动使用本次调用的剩余时间。
    # 指定 timeout_ms（毫秒）只能进一步缩短命令超时，不能延长系统预算。
    # 其他没有生命周期预算的调用方必须显式指定 timeout_ms；cwd 默认工作区根目录。
    # 返回字典：exit_code(int)、stdout(bytes)、stderr(bytes)。非零退出码需调用方检查；
    # 超时等执行异常会抛出。当前实现也限制总输出大小，不会无限收集命令日志。
    def run(self, argv: list[str], timeout_ms: int | None = None, *, cwd: str = ".") -> CommandResult: ...


class ScoringSandbox:
    """Task-bound remote scoring session. Construct through Scorer.sandbox()."""
    _chunk_size = 256 * 1024
    _file_limit = 64 * 1024 * 1024

    def __init__(self, request, copy_task_workspace):
        self._request = request
        self._copy = copy_task_workspace
        self._session_id = None
        self._entered = False

    def __enter__(self):
        if self._entered:
            raise RuntimeError("SCORING_SANDBOX_ALREADY_USED")
        self._entered = True
        self._session_id = self._request("open", copy_task_workspace=self._copy)["session_id"]
        return self

    def _call(self, operation, **params):
        if self._session_id is None:
            raise RuntimeError("SCORING_SANDBOX_NOT_ACTIVE")
        from .errors import RpcError
        try:
            return self._request(operation, session_id=self._session_id, **params)
        except RpcError as error:
            if error.code == "SCORING_FILE_NOT_FOUND":
                raise FileNotFoundError(params.get("path")) from error
            raise

    def run(self, argv: list[str], timeout_ms: int | None = None, *, cwd: str = ".") -> CommandResult:
        if not isinstance(argv, list) or not argv or any(not isinstance(v, str) or not v for v in argv):
            raise TypeError("SESSION_COMMAND_REQUIRES_ARGV")
        if timeout_ms is not None and (type(timeout_ms) is not int or timeout_ms <= 0):
            raise ValueError("SESSION_COMMAND_TIMEOUT_REQUIRED")
        result = self._call("run", argv=argv, cwd=cwd, timeout_ms=timeout_ms)
        return {"exit_code": result["exit_code"], "stdout": bytes(result["stdout"]), "stderr": bytes(result["stderr"])}

    def write_file(self, path: str, content: bytes) -> None:
        if not isinstance(content, bytes):
            raise TypeError("SANDBOX_FILE_MUST_BE_BYTES")
        if len(content) > self._file_limit:
            raise ValueError("SANDBOX_FILE_LIMIT")
        for offset in range(0, max(1, len(content)), self._chunk_size):
            self._call("write", path=str(path), offset=offset, content=list(content[offset:offset + self._chunk_size]))

    def read_file(self, path: str) -> bytes:
        content = bytearray()
        while True:
            result = self._call("read", path=str(path), offset=len(content))
            chunk = bytes(result["content"])
            if len(chunk) > self._chunk_size or len(content) + len(chunk) > self._file_limit:
                raise ValueError("SANDBOX_FILE_LIMIT")
            content.extend(chunk)
            if len(chunk) < self._chunk_size:
                return bytes(content)

    def export_file(self, path: str, *, media_type: str = "application/octet-stream") -> ArtifactReference:
        return self._call("export", path=str(path), media_type=media_type)

    def __exit__(self, exc_type, exc, traceback):
        try:
            self._call("close")
        except Exception:
            # Preserve the original failure. Worker teardown is the final cleanup
            # owner even if timeout/cancellation makes a close callback impossible.
            if exc_type is None:
                raise
        finally:
            self._session_id = None
        return False
