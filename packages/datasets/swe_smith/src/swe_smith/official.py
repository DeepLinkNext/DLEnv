"""SWE-Smith 官方仓库配置；仅数据集包依赖它，公共调度路径不识别仓库。"""
from functools import lru_cache
import re
import shlex
from swesmith.profiles import registry


@lru_cache(maxsize=512)
def profile(repo):
    return registry.get(repo)


def installation_argv(repo):
    """Install the current checkout using the pinned official repository profile.

    Images contain an installation rooted at /testbed. A copied checkout must
    be installed again, especially for editable Python packages with src layout.
    """
    from swesmith.profiles.python import PythonProfile
    repository = profile(repo)
    # install_cmds is a PythonProfile extension, not a RepoProfile field.
    # Other pinned profiles keep their own test command and image dependencies.
    commands = getattr(repository, "install_cmds", [])
    if repo == "swesmith/pandas-dev__pandas.95280573":
        # The immutable image already fetched this profile's version metadata.
        # Verify it locally instead of fetching mutable upstream branches/tags
        # again in every copied agent and scoring checkout. Still rebuild the
        # current candidate, using the image's installed build dependencies.
        pandas_build = "python -m pip install -ve . --no-build-isolation -Ceditable-verbose=true"
        if commands[:3] != [
            "git remote add upstream https://github.com/pandas-dev/pandas.git",
            "git fetch upstream --tags",
            pandas_build,
        ]:
            raise ValueError("SWE_SMITH_UNEXPECTED_PANDAS_INSTALL_COMMANDS")
        commands = [
            _cached_git_metadata_command(
                "v3.0.0.dev0", "dc37a6d035474c25932d805cfe50a47b04916a83",
                "95280573e15be59036f98d82a8792599c10c6603",
                "v3.0.0.dev0-1992-g95280573e1",
            ),
            "export PIP_NO_INDEX=1",
            # Limit native build memory within the task container's budget.
            f"{pandas_build} -Ccompile-args=-j1",
            *commands[3:],
        ]
    if repo == "swesmith/pydantic__pydantic.acb0f10f":
        # OS dependencies belong to the pinned image. Its uv installation is
        # inside root's private home, so bootstrap the tested version once in
        # this task's writable home. Keep the Makefile's frozen dependency sync
        # without developer Git hooks or privileged image-build commands.
        commands = [
            'if ! "$HOME/.local/bin/uv" --version >/dev/null 2>&1; then pipx install uv==0.13.0; fi',
            '"$HOME/.local/bin/uv" sync --frozen --group all --all-extras',
        ]
    if repo == "swesmith/facebookresearch__hydra.0f03eb60":
        # Hydra's setup.py imports pkg_resources. Reuse the fixed image's
        # setuptools 75.8.0 instead of resolving an incompatible build backend
        # in pip's temporary environment. Install the actual copied checkout.
        commands = [
            "pip install --no-build-isolation -e ." if cmd == "pip install -e ." else cmd
            for cmd in commands
        ]
    if repo == "swesmith/pudo__dataset.5c2dc8d3":
        # Image-build easy_install defaults to the read-only Conda prefix.
        commands = ["python setup.py install --user" if cmd == "python setup.py install" else cmd for cmd in commands]
    if repo == "swesmith/cloudpipe__cloudpickle.6220b0ce":
        # This immutable checkout declares the legacy Flit metadata table;
        # Flit 4 removed it. Install the compatible backend in the task home.
        commands = ["python -m pip install 'flit_core>=3.4,<4'", "python -m pip install --no-build-isolation -e ."]
    if repo == "swesmith/amueller__word_cloud.ec24191c":
        from .repository import WHEELHOUSE_DIRECTORY
        # The pinned image omits Cython and setuptools-scm. Use the dataset's
        # locked wheels for pip's isolated build of each working checkout.
        commands = [
            f'export PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/{WHEELHOUSE_DIRECTORY}" PIP_DISABLE_PIP_VERSION_CHECK=1',
            *commands,
        ]
    if repo == "swesmith/stanfordnlp__dspy.651a4c71":
        from .repository import WHEELHOUSE_DIRECTORY
        # The image contains the core runtime, but not the test dependencies
        # declared by this checkout. Freeze image versions before installing
        # the declared test dependencies, including the local LiteLLM proxy
        # fixture. Read its extras from the image's fixed LiteLLM metadata.
        constraints = '"$HOME/.uenv-dspy-image-constraints.txt"'
        freeze = (
            "import importlib.metadata as m, os; from pathlib import Path; "
            "assert m.version('litellm')=='1.74.3', 'SWE_SMITH_UNEXPECTED_LITELLM_IMAGE_VERSION'; "
            "from packaging.requirements import Requirement; "
            "extra=[r for text in m.requires('litellm') or [] if (r:=Requirement(text)).marker "
            "and 'extra' in str(r.marker) and r.marker.evaluate({'extra':'proxy'})]; "
            "mutable={'dspy',*[r.name.lower().replace('_','-') for r in extra]}; "
            "rows=sorted({d.metadata['Name']+'=='+d.version for d in m.distributions() "
            "if d.metadata.get('Name') and d.metadata['Name'].lower().replace('_','-') not in mutable}); "
            "Path(os.environ['HOME'],'.uenv-dspy-image-constraints.txt').write_text('\\n'.join(rows)+'\\n'); "
            "Path(os.environ['HOME'],'.uenv-dspy-proxy-requirements.txt').write_text("
            "'\\n'.join(str(r).split(';',1)[0].strip() for r in extra)+'\\n')"
        )
        commands = [f'export PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/{WHEELHOUSE_DIRECTORY}" PIP_DISABLE_PIP_VERSION_CHECK=1',
                    "python -s -c " + shlex.quote(freeze),
                    *["PIP_CONSTRAINT=" + constraints + " " + cmd for cmd in commands],
                    'python -m venv --system-site-packages "$HOME/.uenv-dspy-proxy"',
                    '"$HOME/.uenv-dspy-proxy/bin/python" -m pip install --constraint ' + constraints +
                    ' --requirement "$HOME/.uenv-dspy-proxy-requirements.txt"'
                    ' sse-starlette==3.0.3 starlette==0.46.2',
                    "python -c " + shlex.quote(
                        "import os,sys,shlex; from pathlib import Path; root=Path(os.environ['HOME']); "
                        "origin=Path(sys.argv[1]); python=Path(sys.argv[2]); "
                        "assert origin.is_file() and python.is_file(); "
                        "directory=root/'.uenv-dspy-proxy-cli'; directory.mkdir(exist_ok=True); "
                        "shim=directory/'litellm'; shim.unlink(missing_ok=True); "
                        "shim.write_text('#!/bin/sh\\nexec '+shlex.join([str(python),str(origin)])+' \\\"$@\\\"\\n'); "
                        "shim.chmod(0o755)"
                    ) + ' /opt/miniconda3/envs/testbed/bin/litellm "$HOME/.uenv-dspy-proxy/bin/python"',
                    "python -m pip install --user --constraint " + constraints +
                    " pytest==8.3.5 pytest-mock==3.14.0 pytest-asyncio==0.26.0"
                    " Pillow==11.1.0 datamodel-code-generator==0.26.3 mcp==1.5.0"]
    if repo == "swesmith/Project-MONAI__MONAI.a09c1f08":
        # This fixed image already satisfies MONAI's build-system requirements,
        # including Torch 2.5.1. A fresh PEP 517 build environment resolves the
        # unbounded torch>=1.13.1 requirement again (and a different CUDA stack).
        # Build the copied checkout with its existing compatible image runtime.
        commands = [
            "python -m pip install --no-build-isolation -e ."
            if cmd == "python -m pip install -e ." else cmd
            for cmd in commands
        ]
        from .repository import WHEELHOUSE_DIRECTORY, git_transport_environment
        # All declared version requirements are already satisfied by this
        # immutable image. Keep the original -U development installer while
        # constraining it to those versions, rather than fetching new ITK/CUDA
        # distributions for every environment and scoring checkout.
        freeze = (
            "import importlib.metadata as m, os; from pathlib import Path; "
            "assert m.version('torch')=='2.5.1', 'SWE_SMITH_UNEXPECTED_MONAI_IMAGE_VERSION'; "
            "rows=sorted({d.metadata['Name']+'=='+d.version for d in m.distributions() "
            "if d.metadata.get('Name') and d.metadata['Name'].lower().replace('_','-')!='monai'}); "
            "Path(os.environ['HOME'],'.uenv-monai-image-constraints.txt').write_text('\\n'.join(rows)+'\\n')"
        )
        # The public wheel asset supplies pytest, absent from the image.
        # -s reads only image metadata again on the scoring installation;
        # normal installation and tests still retain their task user-site.
        commands = [
            f'export PIP_NO_INDEX=1 PIP_FIND_LINKS="$HOME/{WHEELHOUSE_DIRECTORY}" PIP_DISABLE_PIP_VERSION_CHECK=1',
            'python -s -c ' + shlex.quote(freeze),
            'export PIP_CONSTRAINT="$HOME/.uenv-monai-image-constraints.txt"',
            'export ' + shlex.join(f'{key}={value}' for key, value in git_transport_environment().items()),
            *commands,
            "python -m pip install --user pytest==8.3.5",
        ]
    if repo == "swesmith/sunpy__sunpy.f8edfd5c":
        # The image's March 2025 IERS data expires before this experiment.
        # Refresh only the public data distribution (Bulletin C 72; expires
        # June 2027), preserving Astropy and pytest's strict warning policy.
        commands = [*commands, "python -m pip install --user astropy-iers-data==0.2026.10.12.1.3.27"]
    if repo == "swesmith/davidhalter__parso.338a5760":
        # setup.py imports Parso, but official task commits can remove imported
        # modules containing hidden doctests. Reuse the pinned image's package
        # metadata/dependencies and expose this checkout without importing it.
        # Repeating this in the scorer points the same task-local link at its
        # independent checkout after the hidden test tree is restored.
        install = "python -c " + shlex.quote(
            "import site; from pathlib import Path; "
            "p = Path(site.getusersitepackages()); p.mkdir(parents=True, exist_ok=True); "
            "(p / 'uenv-parso-checkout.pth').write_text(str(Path.cwd()) + '\\n')"
        )
        commands = [install if cmd == "python setup.py install" else cmd for cmd in commands]
    if commands == []:
        return []
    if not isinstance(commands, list) or any(not isinstance(cmd, str) or not cmd.strip() for cmd in commands):
        raise ValueError('SWE_SMITH_INVALID_INSTALL_COMMANDS')
    # These exact profile steps built the pinned image; checkout reinstallation
    # runs as the task user and reuses those system packages.
    commands = [cmd for cmd in commands
                if not re.fullmatch(r"apt-get update && apt-get install [A-Za-z0-9_.+ =-]+", cmd)]
    if not commands:
        return []
    prefix = 'set -e\n'
    if isinstance(repository, PythonProfile):
        prefix += 'source /opt/miniconda3/bin/activate testbed\n'
    return [['bash', '-lc', prefix + '\n'.join(_installation_command(cmd) for cmd in commands)]]


def _cached_git_metadata_command(tag, tag_commit, revision, description):
    """Fail closed if the pinned image's build-version metadata is incomplete."""
    checks = [
        f'test "$(git rev-parse --verify {shlex.quote(tag + "^{commit}")})" = {shlex.quote(tag_commit)}',
        f'test "$(git describe --tags --long --abbrev=10 {shlex.quote(revision)})" = {shlex.quote(description)}',
    ]
    return " && ".join(checks) + (
        " || { echo SWE_SMITH_CACHED_GIT_METADATA_MISMATCH >&2; exit 1; }"
    )


def _installation_command(command):
    # Pinned Scrapy setup excludes these tests during image construction.
    # Preparation repeats in fresh and restored scoring trees, where the
    # same excluded path may already be absent. Keep that exact exclusion.
    excluded = _excluded_test_path(command)
    if excluded is not None:
        return shlex.join(["rm", "-f", "--", excluded])
    if re.fullmatch(r"git fetch [A-Za-z0-9_. -]+", command):
        from .repository import git_fetch_argv
        return shlex.join(git_fetch_argv(shlex.split(command)[1:]))
    # Profiles also run when rebuilding an image's copied checkout. A remote
    # created during image construction must converge to the same profile URL.
    if not re.fullmatch(r"git remote add [^\n]+", command):
        return command
    arguments = shlex.split(command)
    if (len(arguments) != 5 or arguments[:3] != ['git', 'remote', 'add']
            or not re.fullmatch(r'[A-Za-z0-9_.-]+', arguments[3])
            or not arguments[4].startswith('https://')):
        return command
    name, url = map(shlex.quote, arguments[3:])
    return (f'if git remote get-url -- {name} >/dev/null 2>&1; then '
            f'git remote set-url -- {name} {url}; else '
            f'git remote add -- {name} {url}; fi')



def _excluded_test_path(command):
    if re.fullmatch(r"rm tests/[A-Za-z0-9_/.-]+\.py", command):
        return shlex.split(command)[1]
    return None


def restored_test_paths(repo, paths, expected):
    """Restore hidden tests while retaining the pinned profile's exclusions.

    Exclusions are image-construction rules, never a way to drop a graded
    target. Conflicting official materials must fail explicitly.
    """
    from pathlib import PurePosixPath
    repository = profile(repo)
    excluded = {path for cmd in getattr(repository, 'install_cmds', [])
                if (path := _excluded_test_path(cmd)) is not None}
    if any(target.split('::', 1)[0].removeprefix('./') in excluded for target in expected):
        raise ValueError('SWE_SMITH_EXCLUDED_GRADED_TEST')
    return [path for path in paths if path not in excluded and
            repository._is_test_path(str(PurePosixPath(path).parent), PurePosixPath(path).name)]


def test_command(row):
    from swesmith.profiles.python import PythonProfile
    repository = profile(row['repo'])
    command, paths = repository.get_test_cmd(row)
    if isinstance(repository, PythonProfile) and repository.min_testing and paths:
        # Upstream deduplicates F2P and P2P files separately, then concatenates
        # them. Running a shared file twice can change process-global fixtures
        # (e.g. Modin's warn-once cache). Keep the stable union of every file.
        paths = [str(path) for path in paths]
        unique = list(dict.fromkeys(paths))
        if len(unique) != len(paths):
            suffix = ' ' + ' '.join(paths)
            if not command.endswith(suffix):
                raise ValueError('SWE_SMITH_UNEXPECTED_TEST_FILE_SUFFIX')
            command = command[:-len(suffix)] + ' ' + shlex.join(unique)
    if row['repo'] == "swesmith/pydantic__pydantic.acb0f10f":
        # Same official runner and pytest flags; only relocate its executable
        # from root's private installation to the task-local pinned uv above.
        command = command.replace("/root/.local/bin/uv", '"$HOME/.local/bin/uv"', 1)
    # The corpus has no PR test_patch for the upstream empty -k.
    # test_argv supplies every original graded node instead.
    if command.rstrip().endswith(' -k'):
        command = command.rstrip()[:-3]
    # Preserve the official selection and warning policy while retaining the
    # traceback needed to distinguish a candidate failure from a broken image.
    command = command.replace('--tb=no', '--tb=short')
    if row['repo'] == 'swesmith/stanfordnlp__dspy.651a4c71':
        # The historical DSPy MCP tests expect the 1.5 API; the image's pinned
        # LiteLLM proxy declares MCP 1.10. Keep its official CLI in a separate
        # task-local venv, while pytest still uses the image Python and MCP 1.5.
        if 'pytest ' not in command:
            raise ValueError('SWE_SMITH_UNEXPECTED_DSPY_TEST_COMMAND')
        command = command.replace('pytest ', 'env PATH="$HOME/.uenv-dspy-proxy-cli:$PATH" pytest ', 1)
    return command


def test_argv(row):
    from swesmith.profiles.golang import GoProfile
    command = test_command(row)
    if isinstance(profile(row['repo']), GoProfile):
        # A login shell discards the pinned Go image's /usr/local/go/bin PATH.
        return ['bash', '-c', command]
    if row['repo'] == 'swesmith/python__mypy.e93f06ce':
        # Upstream expects PR test_patch to fill -k, absent in this corpus.
        # Pass every original graded node, including all PASS_TO_PASS nodes,
        # as separate arguments; never silently select only easy/F2P cases.
        from .dataset_adapter import normalize_test_ids
        targets = list(dict.fromkeys(normalize_test_ids(row['FAIL_TO_PASS']) + normalize_test_ids(row['PASS_TO_PASS'])))
        if not targets or any('::' not in target for target in targets):
            raise ValueError('SWE_SMITH_INVALID_MYPY_TEST_NODES')
        return ['bash', '-lc', command + ' -- "$@"', 'uenv-smith-tests', *targets]
    return ['bash', '-lc', command]


def grade(repo, output, fail_to_pass, pass_to_pass):
    expected = list(dict.fromkeys([*fail_to_pass, *pass_to_pass]))
    if not expected:
        raise ValueError('SWE_EXPECTED_TESTS_REQUIRED')
    statuses = profile(repo).log_parser(output)
    # Pinned swesmith 0.0.9 harness.grading.test_passed accepts these two states.
    per_test = {name: statuses.get(name) in ('PASSED', 'XFAIL') for name in expected}
    return {'success': all(per_test.values()), 'tests_run': len(statuses),
            'tests_passed': sum(per_test.values()), 'per_test': per_test}
