import re
import shutil
import tarfile
import tempfile
from pathlib import Path

from uenv.sdk import Environment, Observation, TaskSpec, structured_part


class SweSmithEnvironment(Environment):
    """Prepare the exact repository inside the selected Backend session."""

    def reset(self, task: TaskSpec, *, seed: int) -> Observation:
        # task/seed 由 Worker 传入，作者只实现仓库准备和初始观察。
        # task.input 是 models.py:SweSmithInput，包含题目、起始提交、工作区路径及公开资源。
        # prepare_repository 使用系统提供的 self.session 执行命令，
        # 使用 self.artifacts 读取归档；没有归档时使用镜像内的 /testbed 仓库。
        # Backend 已由系统准备；本函数不创建容器，也不运行隐藏测试。

        prepare_repository(task, self.session, self.artifacts, image_path="/testbed")
        input_data = task.input
        return Observation(content=[structured_part(input_data)])


def copy_contents(source, destination):
    """Copy repository entries, never change the platform-owned mount root."""
    source, destination = Path(source), Path(destination)
    for entry in source.iterdir():
        target = destination / entry.name
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, target, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copy2(entry, target, follow_symlinks=False)


def prepare_repository(task, session, artifacts, *, image_path):

    if shutil.which("git") is None:
        from uenv.sdk.errors import RpcError

        raise RpcError("REPOSITORY_GIT_UNAVAILABLE")
    base = task.input.base_commit
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    destination = Path(task.input.workspace_path)
    destination = (session.workspace / destination).resolve()
    if not destination.is_relative_to(session.workspace):
        raise ValueError("REPOSITORY_PATH_OUTSIDE_WORKSPACE")
    destination.mkdir(parents=True, exist_ok=True)
    assets = task.input.runtime_assets
    if assets:
        for reference in assets:
            if reference["media_type"] not in {"application/x-tar", "application/gzip"}:
                raise ValueError("REPOSITORY_ASSET_REQUIRES_TAR")
            with tempfile.TemporaryFile(dir=session.workspace) as data:
                artifacts.copy_artifact(reference, data)
                data.seek(0)
                with tarfile.open(fileobj=data, mode="r:*") as archive:
                    archive.extractall(destination, filter="data")
    else:
        source = Path(image_path)
        if not (source / ".git").exists():
            raise ValueError("REPOSITORY_NOT_PREPARED_IN_RUNTIME")
        copy_contents(source, destination)

    command = [
        "git",
        "-c",
        "safe.directory=" + str(destination),
        "-c",
        "core.hooksPath=/dev/null",
    ]
    # 旧镜像可能没有后来发布的任务分支。仅在固定提交缺失时获取该提交，
    # 不切换到可变分支；获取后仍由下面的 HEAD 校验保证版本一致。
    known = session.run(command + ["cat-file", "-e", base + "^{commit}"], cwd=str(destination))
    if known["exit_code"]:
        if not re.fullmatch(r"swesmith/[A-Za-z0-9_.-]+", task.input.repo):
            raise ValueError("SWE_SMITH_UNKNOWN_REPOSITORY")
        fetched = session.run(command + ["fetch", "--no-tags", "https://github.com/" + task.input.repo + ".git", base], cwd=str(destination))
        if fetched["exit_code"]:
            raise ValueError("SWE_SMITH_FIXED_COMMIT_UNAVAILABLE")
    for arguments in (
        ["reset", "--hard", base],
        ["clean", "-fdx"],
        ["rev-parse", "HEAD"],
    ):

        result = session.run(command + arguments, cwd=str(destination))
        if result["exit_code"] != 0:
            raise ValueError("REPOSITORY_PREPARATION_FAILED")
    if result["stdout"].decode().strip().lower() != base.lower():
        raise ValueError("REPOSITORY_COMMIT_MISMATCH")
    for argv in getattr(task.input, "setup_argv", []):
        result = session.run(argv, cwd=str(destination))
        if result["exit_code"] != 0:
            raise ValueError("REPOSITORY_SETUP_FAILED")
    return destination
