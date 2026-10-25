import subprocess

import pytest

from swe_smith.official import _installation_command


@pytest.mark.parametrize("damage", [None, "missing_tag", "wrong_tag", "missing_revision", "wrong_description"])
def test_cached_git_metadata_is_checked_without_changing_candidate(tmp_path, damage):
    from swe_smith.official import _cached_git_metadata_command

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    git("config", "user.name", "UEnv test")
    git("config", "user.email", "test@invalid")
    source = tmp_path / "candidate.py"
    source.write_text("original\n")
    git("add", ".")
    git("commit", "-qm", "Original tagged revision")
    tag_commit = git("rev-parse", "HEAD")
    git("tag", "v3.0.0.dev0")
    source.write_text("fixed image base\n")
    git("commit", "-qam", "Image source")
    revision = git("rev-parse", "HEAD")
    description = git("describe", "--tags", "--long", "--abbrev=10", revision)
    git("remote", "add", "upstream", "https://network-must-not-be-used.invalid/repo.git")
    source.write_text("uncommitted candidate patch\n")
    if damage == "missing_tag":
        git("tag", "-d", "v3.0.0.dev0")
    elif damage == "wrong_tag":
        git("tag", "-f", "v3.0.0.dev0", revision)
    elif damage == "missing_revision":
        revision = "0" * 40
    elif damage == "wrong_description":
        description = "unexpected-version"
    command = _cached_git_metadata_command("v3.0.0.dev0", tag_commit, revision, description)
    before_head = git("rev-parse", "HEAD")
    for _ in range(2):
        result = subprocess.run(["bash", "-ec", command], cwd=tmp_path, capture_output=True, text=True, timeout=5)
        assert (result.returncode == 0) == (damage is None)
        if damage is not None:
            assert "SWE_SMITH_CACHED_GIT_METADATA_MISMATCH" in result.stderr
        assert source.read_text() == "uncommitted candidate patch\n"
        assert git("rev-parse", "HEAD") == before_head


@pytest.mark.parametrize("existing", [None, "https://github.com/pandas-dev/pandas.git", "https://example.invalid/old.git"])
def test_image_remote_setup_is_repeatable(tmp_path, existing):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    if existing:
        subprocess.run(["git", "remote", "add", "upstream", existing], cwd=tmp_path, check=True)
    command = _installation_command("git remote add upstream https://github.com/pandas-dev/pandas.git")
    for _ in range(2):
        subprocess.run(["bash", "-ec", command], cwd=tmp_path, check=True)
    actual = subprocess.check_output(["git", "remote", "get-url", "upstream"], cwd=tmp_path, text=True)
    assert actual.strip() == "https://github.com/pandas-dev/pandas.git"


def test_remote_setup_does_not_hide_git_errors(tmp_path):
    command = _installation_command("git remote add upstream https://github.com/pandas-dev/pandas.git")
    assert subprocess.run(["bash", "-ec", command], cwd=tmp_path, capture_output=True).returncode != 0


@pytest.mark.parametrize("command", ["python -m pip install -e .", "git remote add upstream https://example.invalid/repo.git && false", "git fetch upstream --tags && false"])
def test_other_installation_commands_are_preserved(command):
    assert _installation_command(command) == command


def test_pydantic_checkout_sync_uses_task_local_uv_without_developer_hooks():
    from swe_smith.official import installation_argv, test_command
    repo = "swesmith/pydantic__pydantic.acb0f10f"
    commands = installation_argv(repo)
    assert commands == [["bash", "-lc", 'set -e\nsource /opt/miniconda3/bin/activate testbed\nif ! "$HOME/.local/bin/uv" --version >/dev/null 2>&1; then pipx install uv==0.13.0; fi\n"$HOME/.local/bin/uv" sync --frozen --group all --all-extras']]
    assert test_command({"repo": repo, "instance_id": "pydantic__pydantic.acb0f10f.func_pm_op_change__vxs2e40i"}) == '"$HOME/.local/bin/uv" run pytest --disable-warnings --color=no --tb=short --verbose'


def test_checkout_setup_reuses_system_dependencies_from_fixed_image():
    from swe_smith.official import installation_argv
    commands = installation_argv("swesmith/jsvine__pdfplumber.02ff4313")
    assert commands == [["bash", "-lc", "set -e\nsource /opt/miniconda3/bin/activate testbed\npip install -e ."]]


def test_official_test_exclusion_is_repeatable(tmp_path):
    (tmp_path / "tests").mkdir()
    path = tmp_path / "tests/test_feedexport.py"
    path.write_text("test fixture")
    command = _installation_command("rm tests/test_feedexport.py")
    for _ in range(2):
        subprocess.run(["bash", "-ec", command], cwd=tmp_path, check=True)
    assert not path.exists()


def test_hydra_checkout_uses_fixed_image_build_dependencies():
    from swe_smith.official import installation_argv
    commands = installation_argv("swesmith/facebookresearch__hydra.0f03eb60")
    assert commands == [["bash", "-lc", "set -e\nsource /opt/miniconda3/bin/activate testbed\npip install --no-build-isolation -e ."]]


def test_parso_checkout_link_does_not_import_broken_task_and_tracks_scoring_tree(tmp_path):
    import json
    import os
    import shlex
    import sys
    from swe_smith.official import installation_argv

    script = installation_argv("swesmith/davidhalter__parso.338a5760")[0][2]
    assert script.startswith("set -e\nsource /opt/miniconda3/bin/activate testbed\n")
    # The pinned image uses Conda Python with a writable user site. Use the
    # base interpreter here so the test runner's venv cannot disable it.
    python = getattr(sys, "_base_executable", sys.executable)
    command = shlex.split(script.splitlines()[-1])
    assert command[0] == "python"
    command[0] = python
    env = dict(os.environ, PYTHONUSERBASE=str(tmp_path / "user"), PYTHONPATH="")
    outside = tmp_path / "outside"
    outside.mkdir()
    for name in ["agent", "scoring"]:
        checkout = tmp_path / name
        package = checkout / "parso"
        package.mkdir(parents=True)
        init = package / "__init__.py"
        init.write_text("raise ImportError('task source deliberately cannot import')\n")
        for _ in range(2):
            subprocess.run(command, cwd=checkout, env=env, check=True, capture_output=True)
        result = subprocess.check_output([
            python, "-c",
            "import importlib.util,json; print(json.dumps(importlib.util.find_spec('parso').origin))",
        ], cwd=outside, env=env, text=True)
        assert json.loads(result) == str(init)
        assert sorted(p.name for p in checkout.iterdir()) == ["parso"]
