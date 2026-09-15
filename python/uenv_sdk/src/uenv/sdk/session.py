"""Public capabilities of an already prepared task workspace."""

from pathlib import Path
from typing import Protocol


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
    def run(self, argv: list[str], timeout_ms: int | None = None, *, cwd: str = ".") -> dict: ...
