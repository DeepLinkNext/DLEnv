"""Prepare the immutable source repository in an Environment or scoring workspace."""
import json
from importlib.resources import files
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from uuid import uuid4


def prepare_repository(task, workspace, copy_artifact):
    staging = ".uenv-repository-" + uuid4().hex
    def checked(argv):
        result = workspace.run(argv)
        if result["exit_code"]:
            raise RuntimeError("REPOSITORY_PREPARATION_FAILED: " + result["stderr"].decode(errors="replace"))
        return result
    checked(["mkdir", staging])
    try:
        archives = []
        for index, reference in enumerate(task.input.runtime_assets):
            if reference["media_type"] not in {"application/x-tar", "application/gzip"}:
                raise ValueError("REPOSITORY_ASSET_REQUIRES_TAR")
            path = f"{staging}/{index}.tar"
            workspace.write_file(path, b"")
            class ArchiveWriter:
                def write(self, content):
                    for offset in range(0, len(content), 256 * 1024):
                        workspace.write_file(staging + "/chunk", content[offset:offset + 256 * 1024])
                        checked([sys.executable, "-c",
                            "import sys; from pathlib import Path; "
                            "p=Path(sys.argv[2]); "
                            "f=open(sys.argv[1],'ab'); f.write(p.read_bytes()); f.close(); p.unlink()",
                            path, staging + "/chunk"])
                    return len(content)
            copy_artifact(reference, ArchiveWriter())
            archives.append(path)
        script = staging + "/prepare.py"
        workspace.write_file(script, files(__package__).joinpath("repository.py").read_bytes())
        workspace.write_file(staging + "/request.json", json.dumps({
            "input": task.input.model_dump(), "archives": archives,
        }).encode())
        checked([sys.executable, script, staging + "/request.json"])
    except BaseException:
        try:
            checked([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)", staging])
        except Exception:
            pass
        raise
    else:
        # Only this invocation's private staging directory is removed.
        checked([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)", staging])


def _prepare(request):
    data = request["input"]
    root = Path.cwd().resolve()
    destination = (root / data["workspace_path"]).resolve()
    if not destination.is_relative_to(root):
        raise ValueError("REPOSITORY_PATH_OUTSIDE_WORKSPACE")
    destination.mkdir(parents=True, exist_ok=True)
    if request["archives"]:
        for path in request["archives"]:
            with tarfile.open(path, mode="r:*") as archive:
                archive.extractall(destination, filter="data")
    else:
        source = Path('/testbed')
        if not (source / ".git").exists():
            raise ValueError("REPOSITORY_NOT_PREPARED_IN_RUNTIME")
        for entry in source.iterdir():
            target = destination / entry.name
            if entry.is_dir() and not entry.is_symlink():
                shutil.copytree(entry, target, dirs_exist_ok=True, symlinks=True)
            else:
                shutil.copy2(entry, target, follow_symlinks=False)
    base = data["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
    command = ["git", "-c", "safe.directory=" + str(destination), "-c", "core.hooksPath=/dev/null"]
    def run(argv, *, cwd):
        result = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=(subprocess.PIPE if argv == command + ["rev-parse", "HEAD"] else None), stderr=None)
        return dict(exit_code=result.returncode, stdout=result.stdout or b"", stderr=b"")
    # 旧镜像可能没有后来发布的任务分支。仅在固定提交缺失时获取该提交，
    # 不切换到可变分支；获取后仍由下面的 HEAD 校验保证版本一致。
    known = run(command + ["cat-file", "-e", base + "^{commit}"], cwd=str(destination))
    if known["exit_code"]:
        if not re.fullmatch(r"swesmith/[A-Za-z0-9_.-]+", data["repo"]):
            raise ValueError("SWE_SMITH_UNKNOWN_REPOSITORY")
        fetched = run(command + ["fetch", "--no-tags", "https://github.com/" + data["repo"] + ".git", base], cwd=str(destination))
        if fetched["exit_code"]:
            raise ValueError("SWE_SMITH_FIXED_COMMIT_UNAVAILABLE")

    # The immutable runtime carries ignored build dependencies (for example
    # FreeType/Qhull). Preserve those caches, as the upstream harness does.
    # Tracked candidate state and non-ignored additions are still removed.
    for arguments in (["reset", "--hard", base], ["clean", "-fd"], ["rev-parse", "HEAD"]):
        result = run(command + arguments, cwd=str(destination))
        if result["exit_code"]:
            raise ValueError("REPOSITORY_PREPARATION_FAILED")
    if result["stdout"].decode().strip().lower() != base.lower():
        raise ValueError("REPOSITORY_COMMIT_MISMATCH")
    for argv in data.get("setup_argv", []):
        if run(argv, cwd=str(destination))["exit_code"]:
            raise ValueError("REPOSITORY_SETUP_FAILED")


if __name__ == "__main__":
    _prepare(json.loads(Path(sys.argv[1]).read_text()))
