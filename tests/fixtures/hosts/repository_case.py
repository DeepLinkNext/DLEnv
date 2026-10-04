"""Synthetic repository with a real hidden test and a model-submitted diff."""

import hashlib
import io
import random
from pathlib import Path
import subprocess
import tarfile
import tempfile


def build_case():
    def reference(content, media):
        digest = "sha256:" + hashlib.sha256(content).hexdigest()
        return {
            "uri": "uenv-file://" + digest,
            "digest": digest,
            "size_bytes": len(content),
            "media_type": media,
        }

    with tempfile.TemporaryDirectory(prefix="uenv-repo-fixture-") as temporary:
        root = Path(temporary)

        def git(*args):
            return subprocess.run(
                [
                    "git",
                    "-c",
                    "user.name=UEnv test",
                    "-c",
                    "user.email=uenv@example.invalid",
                    *args,
                ],
                cwd=root,
                check=True,
                capture_output=True,
                text=True,
            ).stdout

        git("init", "-q")
        (root / "calc.py").write_text(
            "def add(left, right):\n    return left - right\n"
        )
        (root / ".gitignore").write_text("build/\n")
        git("add", "calc.py", ".gitignore")
        git("commit", "-qm", "fixture baseline")
        base = git("rev-parse", "HEAD").strip()
        (root / "build").mkdir()
        (root / "build" / "dependency-source.txt").write_text("immutable runtime build dependency")
        # Incompressible data ensures the repository crosses multiple RPC frames.
        (root / "transfer-test.bin").write_bytes(
            random.Random(42).randbytes(2 * 1024 * 1024)
        )
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w:gz") as stream:
            for path in sorted(root.iterdir()):
                stream.add(path, arcname=path.name)
        (root / "calc.py").write_text(
            "def add(left, right):\n    return left + right\n"
        )
        candidate = git("diff", "--", "calc.py")
        git("reset", "--hard", base)
        (root / "hidden_test.py").write_text(
            "from calc import add\nassert add(2, 3) == 5\nprint('hidden_test.py::test_add PASSED')\n"
        )
        git("add", "-N", "hidden_test.py")
        hidden = git("diff", "--", "hidden_test.py").encode()
    public = archive.getvalue()
    public_ref = reference(public, "application/gzip")
    private_ref = reference(hidden, "text/x-diff")
    return {
        "base_commit": base,
        "candidate": candidate,
        "public": public,
        "public_ref": public_ref,
        "hidden": hidden,
        "private_ref": private_ref,
    }
