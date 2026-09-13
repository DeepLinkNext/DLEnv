"""Standard checksum manifest shared by the platform packager and installer."""

from hashlib import sha256
from pathlib import Path, PurePosixPath


def file_digest(path):
    hasher = sha256()
    with Path(path).open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def payload_files(root):
    root = Path(root)
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not (path.is_file() or path.is_dir()):
            raise ValueError(
                "Release payload must contain only regular files and directories"
            )
        if path.is_file() and path != root / "SHA256SUMS":
            name = path.relative_to(root).as_posix()
            if any(c.isspace() for c in name):
                raise ValueError("Release path cannot contain whitespace")
            files[name] = path
    return files


def write_checksums(root):
    root = Path(root)
    files = payload_files(root)
    (root / "SHA256SUMS").write_text(
        "".join(
            f"{file_digest(path)}  {name}\n" for name, path in sorted(files.items())
        ),
        encoding="utf-8",
    )


def verify_checksums(root):
    root = Path(root)
    if (root / "SHA256SUMS").is_symlink():
        raise ValueError("Checksum manifest cannot be a symlink")
    expected = {}
    for line in (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ", 1)
        path = PurePosixPath(name)
        if (
            len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
            or path.is_absolute()
            or any(p in {"", ".", ".."} for p in name.split("/"))
            or any(c.isspace() for c in name)
            or name in expected
        ):
            raise ValueError("Invalid release checksum manifest")
        expected[name] = digest
    actual = payload_files(root)
    if actual.keys() != expected.keys():
        raise ValueError("Release file set does not match SHA256SUMS")
    for name, path in actual.items():
        if file_digest(path) != expected[name]:
            raise ValueError(f"Release integrity mismatch: {name}")
    return actual
