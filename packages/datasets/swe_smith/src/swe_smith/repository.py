"""Prepare the immutable source repository in an Environment or scoring workspace."""
import json
import os
from importlib.resources import files
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path, PurePosixPath
from uuid import uuid4

WHEELHOUSE_MEDIA_TYPE = 'application/vnd.swe-smith.python-wheelhouse+tar'
WHEELHOUSE_FILENAME = 'uenv-dspy-wheels-cp310-linux-x86_64.tar'
WHEELHOUSE_DIRECTORY = '.uenv-dspy-wheels'


_GIT_TRANSPORT_CONFIG = (("http.version", "HTTP/1.1"), ("http.sslVersion", "tlsv1.2"))


def git_transport_environment():
    """Apply the same transport policy to Git children launched by pip."""
    values = {"GIT_CONFIG_COUNT": str(len(_GIT_TRANSPORT_CONFIG))}
    for index, (key, value) in enumerate(_GIT_TRANSPORT_CONFIG):
        values[f"GIT_CONFIG_KEY_{index}"] = key
        values[f"GIT_CONFIG_VALUE_{index}"] = value
    return values


def git_fetch_argv(arguments):
    """Bound retries to Git transport; retain the final nonzero status."""
    options = [arg for key, value in _GIT_TRANSPORT_CONFIG for arg in ("-c", f"{key}={value}")]
    command = shlex.join(["git", *options, *arguments])
    script = (
        'for uenv_fetch_attempt in 1 2 3; do\n'
        f'  if {command}; then exit 0; else uenv_fetch_status=$?; fi\n'
        '  if [ "$uenv_fetch_attempt" -lt 3 ]; then sleep "$((uenv_fetch_attempt * 2))"; fi\n'
        'done\nexit "$uenv_fetch_status"'
    )
    return ["bash", "-c", script]


def _diagnostic_text(value):
    text = value.decode(errors="replace") if isinstance(value, bytes) else str(value)
    text = re.sub(r"(https?://)[^\s/@]+(?::[^\s/@]*)?@", r"\1[REDACTED]@", text)
    text = re.sub(r"(?i)(authorization\s*[:=]\s*(?:bearer|basic)\s+)\S+", r"\1[REDACTED]", text)
    text = re.sub(r"(?i)((?:password|passwd|token|api[_-]?key|access[_-]?key|secret)\s*[=:]\s*['\"]?)[^\s&'\"]+", r"\1[REDACTED]", text)
    # Keep the failure tail without allowing an unbounded diagnostic artifact.
    return text[-65536:]


def prepare_repository(task, workspace, copy_artifact):
    from .command_output import run_captured
    staging = ".uenv-repository-" + uuid4().hex
    def checked(argv):
        result = run_captured(workspace, argv, prefix='/workspace/.uenv-prepare')
        if result["exit_code"]:
            from uenv.sdk.errors import RpcError
            report = {
                "stage": "repository_preparation", "exit_code": result["exit_code"],
                "argv": [_diagnostic_text(value) for value in argv],
                "stdout_tail": _diagnostic_text(result["stdout"]),
                "stderr_tail": _diagnostic_text(result["stderr"]),
                **({"timed_out": True, "error_code": result["error_code"]} if result.get('timed_out') else {}),
            }
            workspace.write_file("repository-preparation-error.json", json.dumps(report).encode())
            # Runtime already retains explicitly exported evidence on score failure.
            diagnostic = workspace.export_file("repository-preparation-error.json", media_type="application/json")
            raise RpcError(result.get('error_code', "REPOSITORY_PREPARATION_FAILED"), diagnostic_ref=diagnostic)
        return result
    checked(["mkdir", staging])
    try:
        archives = []
        dependency_archives = []
        for index, reference in enumerate(task.input.runtime_assets):
            media_type = reference['media_type']
            if media_type not in {"application/x-tar", "application/gzip", WHEELHOUSE_MEDIA_TYPE}:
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
            (dependency_archives if media_type == WHEELHOUSE_MEDIA_TYPE else archives).append(path)
        script = staging + "/prepare.py"
        workspace.write_file(script, files(__package__).joinpath("repository.py").read_bytes())
        workspace.write_file(staging + "/request.json", json.dumps({
            "input": task.input.model_dump(), "archives": archives,
            "dependency_archives": dependency_archives,
        }).encode())
        checked([sys.executable, script, staging + "/request.json"])
    except BaseException:
        try:
            workspace.run([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)", staging])
        except Exception:
            pass
        raise
    else:
        # Only this invocation's private staging directory is removed.
        checked([sys.executable, "-c", "import shutil,sys; shutil.rmtree(sys.argv[1], ignore_errors=True)", staging])


def _ignore_editable_metadata(repository):
    """Keep setup-generated metadata out of ordinary Git staging and exports."""
    repository = Path(repository).resolve()
    result = subprocess.run(
        ["git", "-c", "safe.directory=" + str(repository), "rev-parse", "--git-path", "info/exclude"],
        cwd=repository, check=True, capture_output=True, text=True,
    )
    exclude = (repository / result.stdout.strip()).resolve()
    if not exclude.is_relative_to(repository):
        raise ValueError("REPOSITORY_EXCLUDE_OUTSIDE_WORKSPACE")
    exclude.parent.mkdir(parents=True, exist_ok=True)
    current = exclude.read_text() if exclude.exists() else ""
    if "*.egg-info" not in current.splitlines():
        with exclude.open("a") as output:
            output.write(("\n" if current and not current.endswith("\n") else "") + "*.egg-info\n")


def _extract_dependency_wheels(paths, root):
    """Public dependency assets are separate from source/hidden test trees."""
    home = Path(os.environ['HOME']).resolve()
    if not home.is_relative_to(root):
        raise ValueError('SWE_SMITH_WHEELHOUSE_OUTSIDE_WORKSPACE')
    destination = home / WHEELHOUSE_DIRECTORY
    if destination.is_symlink():
        raise ValueError('SWE_SMITH_WHEELHOUSE_LINK_NOT_ALLOWED')
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    for path in paths:
        with tarfile.open(path, 'r:*') as archive:
            members = archive.getmembers()
            if not members:
                raise ValueError('SWE_SMITH_EMPTY_WHEELHOUSE')
            for member in members:
                name = PurePosixPath(member.name)
                if (len(name.parts) != 1 or name.is_absolute()
                        or not member.isfile() or not member.name.endswith('.whl')):
                    raise ValueError('SWE_SMITH_INVALID_WHEELHOUSE_ENTRY')
                target = destination / member.name
                if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink != 1)):
                    raise ValueError('SWE_SMITH_WHEELHOUSE_LINK_NOT_ALLOWED')
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW
                with archive.extractfile(member) as source, os.fdopen(os.open(target, flags, 0o600), 'wb') as output:
                    shutil.copyfileobj(source, output)


def _prepare(request):
    data = request["input"]
    root = Path.cwd().resolve()
    destination = (root / data["workspace_path"]).resolve()
    if not destination.is_relative_to(root):
        raise ValueError("REPOSITORY_PATH_OUTSIDE_WORKSPACE")
    destination.mkdir(parents=True, exist_ok=True)
    if request.get('dependency_archives'):
        print('UENV_REPOSITORY_STAGE public_dependencies', file=sys.stderr, flush=True)
        _extract_dependency_wheels(request['dependency_archives'], root)
    print("UENV_REPOSITORY_STAGE copy_source", file=sys.stderr, flush=True)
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
        print("UENV_REPOSITORY_COMMAND " + json.dumps([_diagnostic_text(arg) for arg in argv]), file=sys.stderr, flush=True)
        result = subprocess.run(argv, cwd=cwd, stdin=subprocess.DEVNULL,
                                stdout=(subprocess.PIPE if argv == command + ["rev-parse", "HEAD"] else None), stderr=None)
        print("UENV_REPOSITORY_EXIT " + str(result.returncode), file=sys.stderr, flush=True)
        return dict(exit_code=result.returncode, stdout=result.stdout or b"", stderr=b"")
    # 旧镜像可能没有后来发布的任务分支。仅在固定提交缺失时获取该提交，
    # 不切换到可变分支；获取后仍由下面的 HEAD 校验保证版本一致。
    known = run(command + ["cat-file", "-e", base + "^{commit}"], cwd=str(destination))
    if known["exit_code"]:
        if not re.fullmatch(r"swesmith/[A-Za-z0-9_.-]+", data["repo"]):
            raise ValueError("SWE_SMITH_UNKNOWN_REPOSITORY")
        fetched = run(git_fetch_argv(command[1:] + ["fetch", "--no-tags", "https://github.com/" + data["repo"] + ".git", base]), cwd=str(destination))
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
    _ignore_editable_metadata(destination)
    for argv in data.get("setup_argv", []):
        if run(argv, cwd=str(destination))["exit_code"]:
            raise ValueError("REPOSITORY_SETUP_FAILED")


if __name__ == "__main__":
    _prepare(json.loads(Path(sys.argv[1]).read_text()))
