"""Owned deployment paths, durable state writes and process locks."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import tempfile


def read(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def atomic(path, data, mode=0o600):
    path = Path(path)
    if path.is_symlink():
        raise ValueError(f"Refuse symlink: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    if not isinstance(data, bytes):
        data = data.encode()
    fd, temporary = tempfile.mkstemp(prefix=".uenv-write-", dir=path.parent)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as output:
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def write_json(path, value, mode=0o600):
    atomic(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n", mode)


def safe_home(value):
    path = Path(value).absolute()
    # These paths enter systemd syntax and SQL URLs.
    # Reject ambiguous syntax rather than partially quoting it in multiple layers.
    if not re.fullmatch(r"/[A-Za-z0-9_./-]+", str(path)) or '..' in path.parts:
        raise ValueError("Deployment prefix must be an absolute path without whitespace or shell/systemd metacharacters")
    if path.resolve() != path or len(path.parts) < 3:
        raise ValueError("Deployment prefix must be a dedicated directory without symlink ancestors")
    return path


@contextmanager
def deployment_lock(home):
    import fcntl
    lock = home / ".deployment.lock"
    fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)
