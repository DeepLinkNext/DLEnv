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


def test_pydantic_checkout_sync_uses_image_tools_without_developer_hooks():
    from swe_smith.official import installation_argv
    commands = installation_argv("swesmith/pydantic__pydantic.acb0f10f")
    assert commands == [["bash", "-lc", "set -e\nsource /opt/miniconda3/bin/activate testbed\n/root/.local/bin/uv sync --frozen --group all --all-extras"]]
