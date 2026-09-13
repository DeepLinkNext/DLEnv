import json
import re
import shlex
from copy import deepcopy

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
            "scikit-learn/scikit-learn": "pip install -e . --no-build-isolation",
            "matplotlib/matplotlib": "pip install -e .",
            "pydata/xarray": "pip install -e .",
        }.get(repo)
    # Commands are explicit source instructions, quoted only when building arguments.
    prefix = "" if variant == "pro" else "source /opt/miniconda3/bin/activate testbed; "
    for command in (install,):
        if command:
            setup.append(["bash", "-lc", prefix + command])
    command = row.get("test_cmd")
    if not command:
        if variant == "pro":
            raise ValueError("SWE_PRO_TEST_COMMAND_REQUIRED")
        if runner == "django":
            argv = [
                "python",
                "tests/runtests.py",
                "--verbosity",
                "2",
                "--parallel",
                "1",
                *tests,
            ]
        elif repo == "sympy/sympy" and re.match(
            r"^1\.[0-8](?:\D|$)", str(row.get("version", ""))
        ):
            argv = ["python", "bin/test", *tests]
        else:
            argv = [
                "python",
                "-m",
                "pytest",
                "-rA",
                "-v",
                "-p",
                "no:cacheprovider",
                *tests,
            ]
        command = shlex.join(argv)
    return {
        "setup_argv": setup,
        "pre_test_argv": [["bash", "-lc", prefix + row["pre_test_cmd"]]]
        if row.get("pre_test_cmd")
        else [],
        "test_argv": ["bash", "-lc", prefix + command],
        "cwd": row["workspace_path"],
        "timeout_ms": 600000,
    }


def prepare_row(source, adapter):
    variant = "verified"
    row = deepcopy(source)
    if row.get("benchmark_variant", variant) != variant:
        raise ValueError("SWE package received another benchmark variant")
    row.setdefault("workspace_path", "/workspace/repo")
    row.setdefault("runtime_assets", [])
    # Normalize source aliases once; private expected IDs and test selection
    # must use the same canonical spelling.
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
    runtime = sample_runtime(row)
    if runtime is None and variant in ("verified", "lite"):
        row["runtime"] = {
            "image": "swebench/sweb.eval.x86_64."
            + row["instance_id"].replace("__", "_1776_")
            + ":latest"
        }
    elif runtime is None and variant == "smith":
        instance = row["instance_id"]
        owner, separator, rest = instance.partition("__")
        parts = rest.split(".")
        suffix = (
            owner + "_1776_" + parts[0] + "." + parts[1][:8]
            if separator and len(parts) > 1 and parts[0] and parts[1]
            else instance.replace("__", "_1776_")
        )
        row["runtime"] = {
            "image": ("swebench/swesmith.x86_64." + suffix + ":latest").lower()
        }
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
