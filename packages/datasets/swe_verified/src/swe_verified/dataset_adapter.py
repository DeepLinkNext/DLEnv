import json
import re
import shlex
from copy import deepcopy
from pathlib import PurePosixPath

from uenv.sdk import DatasetAdapter, PreparedSample

from .models import SweVerifiedInput, SweVerifiedPrivateData


class SweVerifiedAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    def normalize(self, row: dict) -> PreparedSample:
        row = prepare_row(row, self)
        return PreparedSample(
            sample_id=str(row["instance_id"]),
            runtime=sample_runtime(row),
            input=SweVerifiedInput(
                instruction=row["problem_statement"],
                repo=row["repo"],
                base_commit=row["base_commit"],
                workspace_path=row["workspace_path"],
                runtime_assets=row["runtime_assets"],
                setup_argv=row["setup_argv"],
            ),
            private_data=SweVerifiedPrivateData(
                test_patch=row["test_patch"],
                reference_patch=row.get("reference_patch"),
                fail_to_pass=normalize_test_ids(row["FAIL_TO_PASS"]),
                pass_to_pass=normalize_test_ids(row["PASS_TO_PASS"]),
                evaluation_plan=row["evaluation_plan"],
            ),
        )


def normalize_test_ids(value):
    if isinstance(value, str):
        value = json.loads(value)
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError("SWE_TEST_IDS_MUST_BE_STRING_ARRAY")
    return list(value)


def sample_runtime(row):
    """Collapse source image names into the one TaskSpec.runtime.image field."""
    candidates = []
    if row.get("runtime") is not None:
        runtime = row["runtime"]
        if not isinstance(runtime, dict) or set(runtime) != {"image"}:
            raise ValueError("INVALID_SWE_SAMPLE_RUNTIME")
        candidates.append(runtime["image"])
    for key in ("image_cache_key", "image_name"):
        if row.get(key) is not None:
            candidates.append(row[key])
    if not candidates:
        return None
    if any(not isinstance(image, str) or not image.strip() for image in candidates):
        raise ValueError("INVALID_SWE_SAMPLE_IMAGE")
    if len(set(candidates)) != 1:
        raise ValueError("CONFLICTING_SWE_SAMPLE_IMAGES")
    return {"image": deepcopy(candidates[0])}


def django_test_modules(test_patch, expected_tests):
    """Run each patched Django test app, including changes to data fixtures."""
    if not isinstance(test_patch, str):
        raise ValueError("SWE_DJANGO_TEST_PATCH_TEXT_REQUIRED")
    paths = re.findall(r"^diff --git a/\S+ b/(tests/\S+)$", test_patch, re.MULTILINE)
    modules = list(dict.fromkeys(path[len("tests/"):].split("/", 1)[0].removesuffix(".py") for path in paths))
    # Regression requirements may span apps outside the patched test files.
    modules.extend(test.split(".", 1)[0] for test in expected_tests
                   if "." in test and all(part.isidentifier() for part in test.split(".")))
    modules = list(dict.fromkeys(modules))
    if not modules or any(not all(part.isidentifier() for part in name.split(".")) for name in modules):
        raise ValueError("SWE_DJANGO_TEST_MODULES_REQUIRED")
    return modules


_MATPLOTLIB_BUILD_REQUIREMENTS_BASE = '''import importlib.metadata,sys
from pip._vendor.packaging.version import Version
for index,(name,minimum) in enumerate([("certifi","2020.06.20"),("numpy","1.19"),("setuptools_scm","7")]):
    try:value=importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:sys.exit(101+index*10)
    if Version(value)<Version(minimum):sys.exit(102+index*10)
'''
_MATPLOTLIB36_BUILD_REQUIREMENTS = _MATPLOTLIB_BUILD_REQUIREMENTS_BASE + 'sys.exit(0)\n'
_MATPLOTLIB37_BUILD_REQUIREMENTS = _MATPLOTLIB_BUILD_REQUIREMENTS_BASE + '''try:import pybind11
except ImportError:sys.exit(141)
if Version(pybind11.__version__)<Version("2.6"):sys.exit(142)
sys.exit(0)
'''


def matplotlib_install_command(version):
    # The official 3.6 image already contains the pinned build requirements.
    # Verify them before using its environment; isolated builds otherwise try
    # to fetch a second dependency environment during scoring.
    checker = {"3.6": _MATPLOTLIB36_BUILD_REQUIREMENTS, "3.7": _MATPLOTLIB37_BUILD_REQUIREMENTS}[version]
    return (
        "python -c " + shlex.quote(checker)
        + " && python -m pip install --no-build-isolation -e ."
    )


def pytest_test_files(test_patch):
    """Match the official file-level pytest selection; retain all grading IDs."""
    if not isinstance(test_patch, str):
        raise ValueError("SWE_PYTEST_TEST_PATCH_TEXT_REQUIRED")
    files = list(dict.fromkeys(re.findall(
        r"^diff --git a/\S+ b/(\S+\.py)$",
        test_patch, re.MULTILINE,
    )))
    if not files or any(
        PurePosixPath(name).is_absolute() or ".." in PurePosixPath(name).parts
        or name.startswith("-") for name in files
    ):
        raise ValueError("SWE_PYTEST_TEST_FILES_REQUIRED")
    return files


# Scikit-learn runs a compiled OpenMP probe while building extensions. Runtime
# /tmp is intentionally noexec; use an invocation-owned executable workspace
# directory without weakening the sandbox or changing dependency versions.
_SCIKIT_LEARN_INSTALL = """import os,pathlib,subprocess,sys,tempfile
with tempfile.TemporaryDirectory(prefix=".uenv-build-", dir=".") as directory:
    environment = dict(os.environ, TMPDIR=str(pathlib.Path(directory).resolve()))
    result = subprocess.run([sys.executable, "-m", "pip", "install", "-e", ".", "--no-build-isolation"], env=environment)
sys.exit(result.returncode)
"""


# Runner compatibility is local to this test invocation. Preserve source
# grading IDs and native test outcomes rather than rewriting parser results.
_LEGACY_PYTEST_RUNNER = "import runpy,sys,pytest\nif pytest.__version__.split('.')[:2] == ['3','3']:\n    import _pytest.python as native\n    original_idval = native._idval\n    class ExplicitEmptyId(str):\n        def __bool__(self):\n            return True\n    def compatible_idval(val,argname,idx,idfn,config=None):\n        if idfn is not None:\n            original_idfn = idfn\n            def idfn(value):\n                label = original_idfn(value)\n                return ExplicitEmptyId('') if isinstance(label,str) and label == '' else label\n        return original_idval(val,argname,idx,idfn,config)\n    native._idval = compatible_idval\nsys.argv = ['pytest'] + sys.argv[1:]\nrunpy.run_module('pytest',run_name='__main__')\n"
_DJANGO_TEST_RUNNER = "import runpy,sys,unittest\noriginal_description = unittest.TextTestResult.getDescription\ndef safe_description(self,test):\n    try:\n        return original_description(self,test)\n    except Exception as error:\n        parent = getattr(test,'test_case',None)\n        if parent is None:\n            raise\n        # Keep the parent test label and its existing failure traceback. An\n        # unsafe parameter repr must not abort printing the remaining errors.\n        return original_description(self,parent)\nunittest.TextTestResult.getDescription = safe_description\nsys.argv = ['tests/runtests.py'] + sys.argv[1:]\nrunpy.run_path('tests/runtests.py',run_name='__main__')\n"


def evaluation_plan(row):
    variant = "verified"
    if "evaluation_plan" in row:
        if any(row.get(key) for key in ("test_cmd", "install_cmd", "pre_test_cmd")):
            raise ValueError("CONFLICTING_SWE_EVALUATION_CONFIGURATION")
        return deepcopy(row["evaluation_plan"])
    repo = row["repo"].strip().lower()
    runner = (
        "multi-runner"
        if variant == "pro"
        else "django"
        if repo == "django/django"
        else "pytest"
    )
    tests = normalize_test_ids(row["FAIL_TO_PASS"]) + normalize_test_ids(
        row["PASS_TO_PASS"]
    )
    setup = []
    install = row.get("install_cmd")
    if install is None:
        install = {
            "scikit-learn/scikit-learn": "python -c " + shlex.quote(_SCIKIT_LEARN_INSTALL),
            "matplotlib/matplotlib": "pip install -e .",
            "pydata/xarray": "pip install -e .",
        }.get(repo)
        if repo == "matplotlib/matplotlib" and str(row.get("version", "")) in {"3.6", "3.7"}:
            install = matplotlib_install_command(str(row["version"]))
    # Commands are explicit source instructions, quoted only when building arguments.
    prefix = "" if variant == "pro" else "source /opt/miniconda3/bin/activate testbed; "
    for command in (install,):
        if command:
            setup.append(["bash", "-lc", prefix + command])
    test_argv = None
    command = row.get("test_cmd")
    if not command:
        if variant == "pro":
            raise ValueError("SWE_PRO_TEST_COMMAND_REQUIRED")
        if runner == "django":
            tests = django_test_modules(row.get("test_patch"), tests)
            argv = [
                "python",
                "-c",
                _DJANGO_TEST_RUNNER,
                "--verbosity",
                "2",
                "--parallel",
                "1",
                *tests,
            ]
        elif repo == "sympy/sympy":
            tests = pytest_test_files(row.get("test_patch"))
            argv = ["python", "bin/test", "--no-colors", "--verbose", *tests]
        else:
            # Grading IDs can contain truncated parameter labels; they are not
            # executable pytest selectors. Select the patched test files instead.
            tests = pytest_test_files(row.get("test_patch"))
            argv = [
                "python",
                "-m",
                "pytest",
                "-rA",
                "-v",
                "-p",
                "no:cacheprovider",
            ]
            argv.extend(tests)
            if repo == "astropy/astropy":
                # Classic output matches the official parser. Pytest 3.3's -o
                # consumes multiple values, so keep it after test selectors.
                argv.extend(["-o", "console_output_style=classic"])
                if any(identifier.endswith("[]") for identifier in normalize_test_ids(row["FAIL_TO_PASS"]) + normalize_test_ids(row["PASS_TO_PASS"])):
                    # Pytest 3.3 treats an explicitly empty author ID as absent.
                    # Keep the author's ID at collection time; do not map scores.
                    argv[1:3] = ["-c", _LEGACY_PYTEST_RUNNER]
        if runner == "django":
            # Import the patched copy, and keep test labels in separate argv
            # entries: the complete suite can exceed Linux's single-arg limit.
            test_argv = [
                "bash", "-lc",
                prefix + 'PYTHONPATH="$PWD${PYTHONPATH:+:$PYTHONPATH}" exec "$@"',
                "uenv-swe-tests", *argv,
            ]
        else:
            command = shlex.join(argv)
    return {
        "setup_argv": setup,
        "pre_test_argv": [["bash", "-lc", prefix + row["pre_test_cmd"]]]
        if row.get("pre_test_cmd")
        else [],
        "test_argv": test_argv or ["bash", "-lc", prefix + command],
        "cwd": row["workspace_path"],
        "timeout_ms": 600000,
    }


def prepare_row(source, adapter):
    variant = "verified"
    row = deepcopy(source)
    required = ("instance_id", "repo", "base_commit", "problem_statement", "test_patch")
    missing = [field for field in required if field not in row]
    if missing:
        raise ValueError("SWE_SOURCE_FIELDS_REQUIRED: " + ", ".join(missing))
    if row.get("benchmark_variant", variant) != variant:
        raise ValueError("SWE package received another benchmark variant")
    row.setdefault("workspace_path", "/workspace/repo")
    row.setdefault("runtime_assets", [])
    # Normalize grading IDs once. Test selection is derived separately from the patch.
    for canonical, alias in (
        ("FAIL_TO_PASS", "fail_to_pass"),
        ("PASS_TO_PASS", "pass_to_pass"),
    ):
        values = [
            normalize_test_ids(row[key]) for key in (canonical, alias) if key in row
        ]
        if not values:
            raise ValueError("SWE_TEST_IDS_REQUIRED:" + canonical)
        if len(values) == 2 and values[0] != values[1]:
            raise ValueError("CONFLICTING_SWE_TEST_IDS")
        tests = values[0]
        if row["repo"].strip().lower() == "django/django":
            normalized = []
            for test in tests:
                match = re.fullmatch(r"(\S+) \(([^)]+)\)", test)
                normalized.append(
                    match.group(2) + "." + match.group(1) if match else test
                )
            tests = normalized
        row[canonical] = tests
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", row["base_commit"]):
        raise ValueError("SWE_REQUIRES_EXACT_BASE_COMMIT")
    # Image identities are supplied with the published sample or package.
    # Never derive a mutable tag while preparing an execution request.
    if "setup_argv" in row and row.get("setup_cmd"):
        raise ValueError("CONFLICTING_SWE_PROVISION_CONFIGURATION")
    row.setdefault(
        "setup_argv",
        [["bash", "-lc", row["setup_cmd"]]] if row.get("setup_cmd") else [],
    )
    row["evaluation_plan"] = evaluation_plan(row)
    row["test_patch"] = adapter.store_text(row["test_patch"])
    reference = row.get("reference_patch", row.get("patch"))
    if reference is not None:
        row["reference_patch"] = adapter.store_text(reference)
    return row
