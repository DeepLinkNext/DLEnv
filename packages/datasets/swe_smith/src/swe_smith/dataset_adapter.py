import json
import re
import shlex
from copy import deepcopy
from pathlib import Path

from uenv.sdk import DatasetAdapter, PreparedSample

from .models import SweSmithInput, SweSmithPrivateData
from .repository import WHEELHOUSE_MEDIA_TYPE, WHEELHOUSE_FILENAME


_PUBLIC_DEPENDENCY_ARCHIVES = {
    'swesmith/stanfordnlp__dspy.651a4c71': WHEELHOUSE_FILENAME,
    'swesmith/Project-MONAI__MONAI.a09c1f08': WHEELHOUSE_FILENAME,
    'swesmith/amueller__word_cloud.ec24191c': 'uenv-word-cloud-build-wheels-cp310-linux-x86_64.tar',
}


class SweSmithAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    @staticmethod
    def read_rows(path):
        # 发布 with-problem-statement 子集：保留原始文件，只跳过没有题目的记录。
        # 同目录锁文件由准备工具写入真实远端提交和镜像摘要；执行时不再解析可变标签。
        lock = None
        for row in DatasetAdapter.read_rows(path):
            if not isinstance(row.get("problem_statement"), str) or not row["problem_statement"].strip():
                continue
            if not row.get("base_commit"):
                if lock is None:
                    lock = json.loads((Path(path).parent / "uenv-source-lock.json").read_text())
                repo = lock["repositories"][row["repo"]]
                row["base_commit"] = repo["commits"][row["instance_id"]]
                row["image_name"] = repo["images"][row["image_name"]]
            archive = _PUBLIC_DEPENDENCY_ARCHIVES.get(row.get('repo'))
            if archive and not any(
                    isinstance(ref, dict) and ref.get('media_type') == WHEELHOUSE_MEDIA_TYPE
                    for ref in row.get('runtime_assets', [])):
                wheelhouse = Path(path).parent / archive
                if not wheelhouse.is_file():
                    raise ValueError('SWE_SMITH_PUBLIC_DEPENDENCY_ASSET_REQUIRED')
                row['_dependency_archive_path'] = str(wheelhouse)
            yield row

    def normalize(self, row: dict) -> PreparedSample:
        row = prepare_row(row, self)
        if row['repo'] in _PUBLIC_DEPENDENCY_ARCHIVES and not any(
                isinstance(ref, dict) and ref.get('media_type') == WHEELHOUSE_MEDIA_TYPE
                for ref in row['runtime_assets']):
            path = row.get('_dependency_archive_path')
            if path is None:
                raise ValueError('SWE_SMITH_PUBLIC_DEPENDENCY_ASSET_REQUIRED')
            reference = self.store_file(path, media_type=WHEELHOUSE_MEDIA_TYPE)
            row['runtime_assets'] = [*row['runtime_assets'], reference]
        return PreparedSample(
            sample_id=str(row["instance_id"]),
            runtime=sample_runtime(row),
            input=SweSmithInput(
                instruction=row["problem_statement"],
                repo=row["repo"],
                base_commit=row["base_commit"],
                workspace_path=row["workspace_path"],
                runtime_assets=row["runtime_assets"],
                setup_argv=row["setup_argv"],
            ),
            private_data=SweSmithPrivateData(
                test_patch=row.get("test_patch"),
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
    variant = "smith"
    if "evaluation_plan" in row:
        if any(row.get(key) for key in ("test_cmd", "install_cmd", "pre_test_cmd")):
            raise ValueError("CONFLICTING_SWE_EVALUATION_CONFIGURATION")
        return deepcopy(row["evaluation_plan"])
    if row["repo"].startswith("swesmith/") and row.get("test_patch") is None:
        from .official import installation_argv, test_argv
        if any(row.get(key) for key in ("test_cmd", "install_cmd", "pre_test_cmd")):
            raise ValueError("SWE_SMITH_PROVIDE_EXPLICIT_EVALUATION_PLAN")
        return {"setup_argv": installation_argv(row["repo"]), "pre_test_argv": [],
                "test_argv": test_argv(row),
                "cwd": row["workspace_path"], "timeout_ms": 600000}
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
    test_argv = None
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
    variant = "smith"
    row = deepcopy(source)
    required = ("instance_id", "repo", "base_commit", "problem_statement")
    missing = [field for field in required if field not in row]
    if missing:
        raise ValueError("SWE_SOURCE_FIELDS_REQUIRED: " + ", ".join(missing))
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
    # Image identities are supplied with the published sample or package.
    # Never derive a mutable tag while preparing an execution request.
    if "setup_argv" in row and row.get("setup_cmd"):
        raise ValueError("CONFLICTING_SWE_PROVISION_CONFIGURATION")
    default_setup = []
    if ("setup_argv" not in row and not row.get("setup_cmd")
            and "evaluation_plan" not in row and row["repo"].startswith("swesmith/")
            and row.get("test_patch") is None):
        from .official import installation_argv
        default_setup = installation_argv(row["repo"])
    row.setdefault(
        "setup_argv",
        [["bash", "-lc", row["setup_cmd"]]] if row.get("setup_cmd") else default_setup,
    )
    row["evaluation_plan"] = evaluation_plan(row)
    if row.get("test_patch") is not None:
        row["test_patch"] = adapter.store_text(row["test_patch"])
    elif not row["repo"].startswith("swesmith/"):
        raise ValueError("SWE_SMITH_TEST_SOURCE_REQUIRED")
    # 官方 patch 引入错误，不能当作参考修复；评分依赖目标测试，不应用它。
    # 原始 bug patch 保留在原始文件，任务执行不需要再传输一份。
    reference = row.get("reference_patch")
    if reference is not None:
        row["reference_patch"] = adapter.store_text(reference)
    return row
