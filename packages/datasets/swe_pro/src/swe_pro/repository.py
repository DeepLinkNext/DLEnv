"""Prepare the immutable source repository in an Environment or scoring workspace."""
import errno
import json
from importlib.resources import files
import os
import re
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from uuid import uuid4


def prepare_repository(task, workspace, copy_artifact):
    from uenv.sdk.errors import RpcError

    staging = ".uenv-repository-" + uuid4().hex
    def checked(argv):
        result = workspace.run(argv)
        if result["exit_code"]:
            code = {13: "REPOSITORY_SOURCE_UNREADABLE", 28: "REPOSITORY_WORKSPACE_CAPACITY_EXCEEDED"}
            raise RpcError(code.get(result["exit_code"], "REPOSITORY_PREPARATION_FAILED"))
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


class _CopyFailure(RuntimeError):
    """Stop copytree immediately instead of accumulating thousands of errors."""
    def __init__(self, error, path):
        self.exit_code = 28 if error.errno == errno.ENOSPC else 13 if error.errno == errno.EACCES else 1
        self.code = {13: "REPOSITORY_SOURCE_UNREADABLE", 28: "REPOSITORY_WORKSPACE_CAPACITY_EXCEEDED"}.get(
            self.exit_code, "REPOSITORY_COPY_FAILED")
        super().__init__(f"{self.code}: {str(path)[:400]}")


def _copy_repository(source, destination, base):
    source = source.resolve()
    # Explicit metadata paths also work with older image Git versions whose
    # ownership check does not accept command-line safe.directory overrides.
    git = ["git", "--git-dir=" + str(source / ".git"), "--work-tree=" + str(source),
           "-c", "core.hooksPath=/dev/null"]

    def ignored_untracked(path):
        relative = path.relative_to(source).as_posix()
        if relative.split("/")[0] == ".git":
            return False
        for arguments in (["ls-files", "-z", "--", ":(literal)" + relative],
                          ["ls-tree", "-r", "--name-only", "-z", base, "--", ":(literal)" + relative]):
            result = subprocess.run(git + arguments, cwd=source, stdin=subprocess.DEVNULL,
                                    capture_output=True)
            if result.returncode or result.stdout:
                return False
        result = subprocess.run(git + ["check-ignore", "--quiet", "--", relative],
                                cwd=source, stdin=subprocess.DEVNULL, capture_output=True)
        return result.returncode == 0

    def ignore(directory, names):
        skipped = []
        for name in names:
            path = Path(directory) / name
            if path.is_symlink():
                continue
            mode = os.R_OK | (os.X_OK if path.is_dir() else 0)
            if not os.access(path, mode):
                if ignored_untracked(path):
                    skipped.append(name)
                else:
                    raise _CopyFailure(PermissionError(errno.EACCES, "unreadable source"), path)
        return skipped

    def copy_file(source_file, target_file):
        try:
            return shutil.copy2(source_file, target_file, follow_symlinks=False)
        except OSError as error:
            raise _CopyFailure(error, source_file) from None

    try:
        shutil.copytree(source, destination, dirs_exist_ok=True, symlinks=True,
                        copy_function=copy_file, ignore=ignore)
    except shutil.Error:
        # Directory metadata errors can still be collected by copytree. Never
        # print their unbounded list through the command-output transport.
        raise _CopyFailure(OSError(errno.EIO, "directory copy failed"), source) from None
    except OSError as error:
        raise _CopyFailure(error, source) from None


def _prepare(request):
    data = request["input"]
    base = data["base_commit"]
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", base):
        raise ValueError("REPOSITORY_REQUIRES_EXACT_COMMIT")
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
        source = Path(data['repo_source_path'])
        if not (source / ".git").exists():
            raise ValueError("REPOSITORY_NOT_PREPARED_IN_RUNTIME")
        _copy_repository(source, destination, base)
    command = ["git", "-c", "safe.directory=" + str(destination), "-c", "core.hooksPath=/dev/null"]
    def run(argv, *, cwd):
        result = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=(subprocess.PIPE if argv == command + ["rev-parse", "HEAD"] else None), stderr=None)
        return dict(exit_code=result.returncode, stdout=result.stdout or b"", stderr=b"")

    # The immutable runtime carries ignored build dependencies (for example
    # FreeType/Qhull). Preserve those caches, as the upstream harness does.
    # Tracked candidate state and non-ignored additions are still removed.
    for arguments in (["reset", "--hard", "--quiet", base], ["clean", "-fdq"], ["rev-parse", "HEAD"]):
        result = run(command + arguments, cwd=str(destination))
        if result["exit_code"]:
            raise ValueError("REPOSITORY_PREPARATION_FAILED")
    if result["stdout"].decode().strip().lower() != base.lower():
        raise ValueError("REPOSITORY_COMMIT_MISMATCH")
    for argv in data.get("setup_argv", []):
        if run(argv, cwd=str(destination))["exit_code"]:
            raise ValueError("REPOSITORY_SETUP_FAILED")


if __name__ == "__main__":
    try:
        _prepare(json.loads(Path(sys.argv[1]).read_text()))
    except _CopyFailure as error:
        print(str(error), file=sys.stderr)
        sys.exit(error.exit_code)
