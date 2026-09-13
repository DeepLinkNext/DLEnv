import re
import shutil
import tarfile
import tempfile
import time
from pathlib import Path

from uenv.sdk import Environment, Observation, structured_part


class SweVerifiedEnvironment(Environment):
    """Prepare the exact repository inside the selected Backend session."""

    def reset(self, task, context) -> Observation:
        context.check()
        prepare_repository(task, context, image_path="/testbed")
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


def prepare_repository(task, context, *, image_path):
    context.check()
    if shutil.which("git") is None:
        from uenv.sdk.errors import RpcError

        raise RpcError("REPOSITORY_GIT_UNAVAILABLE")
    base = task.input.base_commit
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    destination = Path(task.input.workspace_path)
    destination = (context.session.workspace / destination).resolve()
    if not destination.is_relative_to(context.session.workspace):
        raise ValueError("REPOSITORY_PATH_OUTSIDE_WORKSPACE")
    destination.mkdir(parents=True, exist_ok=True)
    assets = task.input.runtime_assets
    if assets:
        for reference in assets:
            context.check()
            if reference["media_type"] not in {"application/x-tar", "application/gzip"}:
                raise ValueError("REPOSITORY_ASSET_REQUIRES_TAR")
            with tempfile.TemporaryFile(dir=context.session.workspace) as data:
                context.artifacts.copy_artifact(reference, data)
                data.seek(0)
                with tarfile.open(fileobj=data, mode="r:*") as archive:
                    archive.extractall(destination, filter="data")
    else:
        source = Path(image_path)
        if not (source / ".git").exists():
            raise ValueError("REPOSITORY_NOT_PREPARED_IN_RUNTIME")
        copy_contents(source, destination)
    context.check()
    command = [
        "git",
        "-c",
        "safe.directory=" + str(destination),
        "-c",
        "core.hooksPath=/dev/null",
    ]
    for arguments in (
        ["reset", "--hard", base],
        ["clean", "-fdx"],
        ["rev-parse", "HEAD"],
    ):
        remaining = max(1, int((context.deadline - time.monotonic()) * 1000))
        result = context.session.run(
            command + arguments, remaining, cwd=str(destination)
        )
        if result["exit_code"] != 0:
            raise ValueError("REPOSITORY_PREPARATION_FAILED")
    if result["stdout"].decode().strip().lower() != base.lower():
        raise ValueError("REPOSITORY_COMMIT_MISMATCH")
    for argv in getattr(task.input, "setup_argv", []):
        remaining = max(1, int((context.deadline - time.monotonic()) * 1000))
        result = context.session.run(argv, remaining, cwd=str(destination))
        if result["exit_code"] != 0:
            raise ValueError("REPOSITORY_SETUP_FAILED")
    return destination
