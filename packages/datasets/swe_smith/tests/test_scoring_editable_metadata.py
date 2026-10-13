"""Exercise the scorer's real Git cleanup around repeated editable installs."""
import subprocess
from types import SimpleNamespace

import pytest

from swe_smith.scorer import _run_swe


@pytest.mark.parametrize("ignored", [False, True])
def test_hidden_test_reset_preserves_editable_metadata(tmp_path, ignored):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.email", "test@example.invalid")
    git("config", "user.name", "test")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests/test_hidden.py").write_text("def test_hidden(): pass\n")
    (tmp_path / "package.py").write_text("value = 1\n")
    (tmp_path / ".gitignore").write_text("*.egg-info/\n" if ignored else "")
    git("add", ".")
    git("commit", "-qm", "Bug Patch")
    git("rm", "tests/test_hidden.py")
    git("commit", "-qm", "Remove F2P Tests")
    base = git("rev-parse", "HEAD")
    # Metadata created by prepare_repository; user egg-link points at this tree.
    metadata = tmp_path / "package.egg-info"
    metadata.mkdir()
    (metadata / "PKG-INFO").write_text("Name: package\nVersion: 1\n")
    (tmp_path / "untracked.py").write_text("unrelated file must be removed")
    setup_calls = []

    class Sandbox:
        def run(self, argv, timeout, *, cwd):
            stdout, stderr = argv[4:6]
            original = argv[6:]
            result = self._run(original, cwd)
            self.write_file(stdout, result['stdout'])
            self.write_file(stderr, result['stderr'])
            return dict(exit_code=result['exit_code'], stdout=b'', stderr=b'')

        def _run(self, argv, cwd):
            if argv == ["stop-after-install"]:
                return dict(exit_code=7, stdout=b"", stderr=b"expected fixture stop")
            if argv == ["verify-install"]:
                setup_calls.append(True)
                assert (metadata / "PKG-INFO").is_file()
                assert (tmp_path / "tests/test_hidden.py").is_file()
                assert not (tmp_path / "untracked.py").exists()
                return dict(exit_code=0, stdout=b"", stderr=b"")
            if len(argv)>1 and argv[0]=='git' and 'apply' in argv:
                argv=[*argv[:-1],str(tmp_path / '.candidate.patch')]
            result = subprocess.run(argv, cwd=cwd, capture_output=True)
            return dict(exit_code=result.returncode, stdout=result.stdout, stderr=result.stderr)

        def write_file(self, path, content):
            if path == "/workspace/.uenv-candidate.patch":
                assert content.startswith(b"diff --git")
                (tmp_path / '.candidate.patch').write_bytes(content)
            else:
                (tmp_path / path.rsplit('/', 1)[1]).write_bytes(content)

        def read_file(self, path):
            return (tmp_path / path.rsplit('/', 1)[1]).read_bytes()

    task_input = SimpleNamespace(
        setup_argv=[["verify-install"]], model_dump=lambda: {"base_commit": base}
    )
    request = SimpleNamespace(
        task=SimpleNamespace(input=task_input),
        private_data=SimpleNamespace(model_dump=lambda: {
            "evaluation_plan": {"cwd": str(tmp_path), "timeout_ms": 10000, "setup_argv": [["stop-after-install"]]}
        }),
        final_answer=[{"kind": "text", "text": "diff --git a/package.py b/package.py\n--- a/package.py\n+++ b/package.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"}],
    )
    outcome = _run_swe(request, None, Sandbox(), "pytest")
    assert setup_calls == [True]
    assert outcome["status"] == "error"
    assert outcome["error"]["code"] == "TEST_EXECUTION_SETUP_FAILED"
    assert outcome["success"] is None
