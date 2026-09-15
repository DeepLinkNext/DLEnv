# 任务执行前的仓库准备，由 Worker 的 EnvironmentHost 调用 reset。
# 本文件在 Backend 已经创建的执行环境中运行，不负责选择或创建容器。
# 流程：获取仓库 → 恢复到指定提交 → 执行公开准备命令 → 返回公开任务 Observation。
# 隐藏测试和候选补丁评估在 evaluation.py 中进行，不在此阶段读取私有答案。

import re
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from uenv.sdk import Environment, Observation, structured_part


class SweProEnvironment(Environment):
    """Prepare the exact repository inside the selected Backend session."""

    def reset(self, task, context) -> Observation:
        # context 提供任务期限、文件读取接口和当前 Backend 会话。
        context.check()
        # 有 runtime_assets 时从归档准备仓库；否则读取 SWE-Pro 镜像内的 /app。
        prepare_repository(task, context, image_path="/app")
        input_data = task.input
        # 返回整个公开输入的结构化内容，而不仅是一段题目文字。
        return Observation(content=[structured_part(input_data)])


def copy_contents(source, destination):
    """Copy repository entries, never change the platform-owned mount root."""
    # 按条目复制，保留符号链接；不删除或替换平台挂载的目标根目录。
    # evaluation.py 也复用它，把只读候选工作区复制到可写的私有评分工作区。
    source, destination = Path(source), Path(destination)
    for entry in source.iterdir():
        target = destination / entry.name
        if entry.is_dir() and not entry.is_symlink():
            shutil.copytree(entry, target, dirs_exist_ok=True, symlinks=True)
        else:
            shutil.copy2(entry, target, follow_symlinks=False)


def prepare_repository(task, context, *, image_path):
    # 仓库准备依赖执行环境中的 git；缺少工具属于运行环境错误。
    context.check()
    if shutil.which("git") is None:
        from uenv.sdk.errors import RpcError

        raise RpcError("REPOSITORY_GIT_UNAVAILABLE")
    # 只接受完整提交哈希，避免同一任务因分支移动而使用不同起点。
    base = task.input.base_commit
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    # 将任务路径解析到当前会话中，并拒绝指向工作区之外的路径。
    destination = Path(task.input.workspace_path)
    destination = (context.session.workspace / destination).resolve()
    if not destination.is_relative_to(context.session.workspace):
        raise ValueError("REPOSITORY_PATH_OUTSIDE_WORKSPACE")
    destination.mkdir(parents=True, exist_ok=True)
    assets = task.input.runtime_assets
    if assets:
        # 从系统文件接口读取归档；不把 ArtifactRef 当作任意 URL 自行下载。
        for reference in assets:
            context.check()
            if reference["media_type"] not in {"application/x-tar", "application/gzip"}:
                raise ValueError("REPOSITORY_ASSET_REQUIRES_TAR")
            with tempfile.TemporaryFile(dir=context.session.workspace) as data:
                context.artifacts.copy_artifact(reference, data)
                data.seek(0)
                with tarfile.open(fileobj=data, mode="r:*") as archive:
                    # 使用 tarfile 的 data 过滤器，限制越界路径、危险链接等归档成员。
                    archive.extractall(destination, filter="data")
    else:
        # 没有独立归档时，镜像必须已经提供包含 .git 的仓库，不在这里联网克隆。
        source = Path(image_path)
        if not (source / ".git").exists():
            raise ValueError("REPOSITORY_NOT_PREPARED_IN_RUNTIME")
        copy_contents(source, destination)
    context.check()
    # 指定受信任仓库目录，并禁用 Git 钩子，避免准备过程触发仓库附带的钩子程序。
    command = [
        "git",
        "-c",
        "safe.directory=" + str(destination),
        "-c",
        "core.hooksPath=/dev/null",
    ]
    # reset 恢复跟踪文件，clean 清理未跟踪及被忽略的文件，最后核对实际 HEAD。
    for arguments in (
        ["reset", "--hard", base],
        ["clean", "-fdx"],
        ["rev-parse", "HEAD"],
    ):
        # 每条命令使用本次任务的剩余时间，不重新获得一份完整超时预算。
        remaining = max(1, int((context.deadline - time.monotonic()) * 1000))
        result = context.session.run(
            command + arguments, remaining, cwd=str(destination)
        )
        if result["exit_code"] != 0:
            raise ValueError("REPOSITORY_PREPARATION_FAILED")
    if result["stdout"].decode().strip().lower() != base.lower():
        raise ValueError("REPOSITORY_COMMIT_MISMATCH")
    # 仓库恢复完成后执行公开的准备命令，例如安装项目依赖。
    for argv in getattr(task.input, "setup_argv", []):
        remaining = max(1, int((context.deadline - time.monotonic()) * 1000))
        result = context.session.run(argv, remaining, cwd=str(destination))
        if result["exit_code"] != 0:
            raise ValueError("REPOSITORY_SETUP_FAILED")
    return destination
