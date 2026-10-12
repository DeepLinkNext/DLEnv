import subprocess

import pytest

from swe_smith.official import _installation_command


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
    assert test_command({"repo": repo, "instance_id": "pydantic__pydantic.acb0f10f.func_pm_op_change__vxs2e40i"}) == '"$HOME/.local/bin/uv" run pytest --disable-warnings --color=no --tb=no --verbose'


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
