# 数据准备入口，由 Bridge/SDK 在提交任务前调用，不在 Agent 的交互循环中运行。
# 输入是一条 SWE-Pro 原始样本；输出 PreparedSample 将公开任务与私有评分材料分开。
# normalize → prepare_row：统一源字段、检查冲突、整理测试命令、保存补丁文件引用。
# 后续由 SDK 组装 TaskSpec；Adapter 不与 Hub 自行协商数据，也不调度 Worker。

import json
import re
import shlex
from copy import deepcopy
from pathlib import Path

from uenv.sdk import DatasetAdapter, PreparedSample

from .models import SweProInput, SweProPrivateData


class SweProAdapter(DatasetAdapter):
    """Dataset-owned normalization; runtime resources are prepared by Environment."""

    @staticmethod
    def read_rows(path):
        # 官方 Parquet 的测试命令位于配套目录，不在数据表中。
        # 目录必须由发布者提供；Worker 不访问发布机器，也不在线下载脚本。
        for row in DatasetAdapter.read_rows(path):
            if "evaluation_plan" not in row and not row.get("test_cmd"):
                instance = row["instance_id"]
                if Path(instance).name != instance or instance in (".", ".."):
                    raise ValueError("SWE_PRO_INVALID_INSTANCE_ID")
                scripts = Path(path).parent / "official" / "run_scripts" / instance
                row["test_script"] = (scripts / "run_script.sh").read_text()
                row["test_parser"] = (scripts / "parser.py").read_text()
            yield row

    def normalize(self, row: dict) -> PreparedSample:
        # 先把原始格式整理完整，再按 models.py 中的类型构造公开和私有数据。
        row = prepare_row(row, self)
        return PreparedSample(
            sample_id=str(row["instance_id"]),
            # 样本镜像信息进入统一 runtime 字段；不会据此改选 Agent 或 Backend。
            runtime=sample_runtime(row),
            input=SweProInput(
                instruction=row["problem_statement"],
                repo=row["repo"],
                base_commit=row["base_commit"],
                workspace_path=row["workspace_path"],
                runtime_assets=row["runtime_assets"],
                setup_argv=row["setup_argv"],
            ),
            # 测试补丁、测试名单与测试计划不进入上面的公开 input。
            private_data=SweProPrivateData(
                test_patch=row["test_patch"],
                reference_patch=row.get("reference_patch"),
                fail_to_pass=normalize_test_ids(row["FAIL_TO_PASS"]),
                pass_to_pass=normalize_test_ids(row["PASS_TO_PASS"]),
                evaluation_plan=row["evaluation_plan"],
                test_script=row.get("test_script"),
                test_parser=row.get("test_parser"),
            ),
        )


def normalize_test_ids(value):
    # 源数据有字符串列表、JSON字符串，也有使用单双引号的Python列表文本。
    # 对外始终输出 list[str]；空列表可通过此处校验，评分阶段另行检查目标测试是否为空。
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            # 只解析字面量，不执行文本中的函数或代码；结果仍必须是字符串列表。
            import ast

            try:
                value = ast.literal_eval(value)
            except (ValueError, SyntaxError) as exc:
                raise ValueError("SWE_PRO_TEST_IDS_MUST_BE_STRING_ARRAY") from exc
    if not isinstance(value, list) or any(
        not isinstance(item, str) or not item.strip() for item in value
    ):
        raise ValueError("SWE_TEST_IDS_MUST_BE_STRING_ARRAY")
    return list(value)


def sample_runtime(row):
    """Collapse source image names into the one TaskSpec.runtime.image field."""
    # 兼容源文件中的历史字段名，但最终只保留一个镜像值。
    # 同时给出多个不同镜像时直接报错，不设置隐含的字段优先级。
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
        # 样本没有指定镜像时，不在这里猜测或生成镜像名；交给统一运行资源规则处理。
        return None
    if any(not isinstance(image, str) or not image.strip() for image in candidates):
        raise ValueError("INVALID_SWE_SAMPLE_IMAGE")
    if len(set(candidates)) != 1:
        raise ValueError("CONFLICTING_SWE_SAMPLE_IMAGES")
    # 此处只做字段归一；镜像是否包含固定 digest 由后续系统 RuntimeSpec 校验。
    return {"image": deepcopy(candidates[0])}


def evaluation_plan(row):
    # 私有评分命令的准备函数，与公开的 setup_argv 分开：后者用于 Agent 开始前。
    # 本包 variant 固定为 pro；下面保留的非 pro 分支在当前调用中不会被选中。
    variant = "pro"
    if row.get("test_script") or row.get("test_parser"):
        if not row.get("test_script") or not row.get("test_parser"):
            raise ValueError("SWE_PRO_TEST_SCRIPT_AND_PARSER_REQUIRED")
        if any(
            row.get(key)
            for key in ("evaluation_plan", "test_cmd", "install_cmd", "pre_test_cmd")
        ):
            raise ValueError("CONFLICTING_SWE_EVALUATION_CONFIGURATION")
        selected = normalize_test_ids(row["selected_test_files_to_run"])
        # 官方 harness 仅执行 before_repo_set_cmd 的最后一行，以恢复测试文件；
        # 不能重放前面的 reset，否则会抹掉 Agent 提交的补丁。
        restore = row["before_repo_set_cmd"].strip().splitlines()[-1]
        return {
            "setup_argv": [],
            "pre_test_argv": [["bash", "-lc", restore]],
            "test_argv": ["bash", "/workspace/.uenv-pro-run.sh", ",".join(selected)],
            "cwd": row["workspace_path"],
            "timeout_ms": 600000,
        }
    if "evaluation_plan" in row:
        # 已给出标准计划时直接沿用，禁止旧命令字段再提供另一套有效配置。
        if any(row.get(key) for key in ("test_cmd", "install_cmd", "pre_test_cmd")):
            raise ValueError("CONFLICTING_SWE_EVALUATION_CONFIGURATION")
        return deepcopy(row["evaluation_plan"])
    # 没有标准计划时，把源样本中的安装/测试命令转换为 EvaluationPlan。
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
        # 只有源数据未提供 install_cmd 时才使用这些仓库的默认安装方式。
        install = {
            "scikit-learn/scikit-learn": "pip install -e . --no-build-isolation",
            "matplotlib/matplotlib": "pip install -e .",
            "pydata/xarray": "pip install -e .",
        }.get(repo)
    # 安装和测试命令来自准备阶段的源数据；bash -lc 表示执行给定的 Shell 命令字符串。
    # 它们不是从 Agent 回答中解析出来的命令。
    # Commands are explicit source instructions, quoted only when building arguments.
    prefix = "" if variant == "pro" else "source /opt/miniconda3/bin/activate testbed; "
    for command in (install,):
        if command:
            setup.append(["bash", "-lc", prefix + command])
    command = row.get("test_cmd")
    if not command:
        if variant == "pro":
            # SWE-Pro 不假定所有项目都使用 pytest，必须由源数据明确给出测试命令。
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
    # 三个命令阶段由 scorer.py 按顺序执行；cwd 是私有评分环境中的仓库目录。
    # 600000 毫秒是生成计划时的测试时间上限，实际还受整条任务剩余时间约束。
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
    # 拷贝后再归一化，避免修改调用方持有的原始样本。
    variant = "pro"
    row = deepcopy(source)
    required = ("instance_id", "repo", "base_commit", "problem_statement", "test_patch")
    missing = [field for field in required if field not in row]
    if missing:
        raise ValueError("SWE_SOURCE_FIELDS_REQUIRED: " + ", ".join(missing))
    if row.get("benchmark_variant", variant) != variant:
        raise ValueError("SWE package received another benchmark variant")
    # 默认把仓库放在平台工作区下的 repo 目录；无独立归档时使用镜像预置仓库。
    row.setdefault("workspace_path", "/workspace/repo")
    row.setdefault("runtime_assets", [])
    # Normalize source aliases once; private expected IDs and test selection
    # must use the same canonical spelling.
    # 大小写两种源字段表示同一份测试名单；两者同时存在但内容不一致就拒绝。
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
            # 将 Django 的“方法名 (类名)”写法转成“类名.方法名”，统一测试编号。
            normalized = []
            for test in tests:
                match = re.fullmatch(r"(\S+) \(([^)]+)\)", test)
                normalized.append(
                    match.group(2) + "." + match.group(1) if match else test
                )
            tests = normalized
        row[canonical] = tests
    # 准备时先检查起始版本；Environment 真正恢复仓库时还会核对 HEAD。
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", row["base_commit"]):
        raise ValueError("SWE_REQUIRES_EXACT_BASE_COMMIT")
    # Image identities are supplied with the published sample or package.
    # Never derive a mutable tag while preparing an execution request.
    # 公开仓库准备命令也只允许一个来源：标准 argv 列表，或转换前的 setup_cmd。
    if "setup_argv" in row and row.get("setup_cmd"):
        raise ValueError("CONFLICTING_SWE_PROVISION_CONFIGURATION")
    row.setdefault(
        "setup_argv",
        [["bash", "-lc", row["setup_cmd"]]] if row.get("setup_cmd") else [],
    )
    row["evaluation_plan"] = evaluation_plan(row)
    for field in ("test_script", "test_parser"):
        if row.get(field) is not None:
            row[field] = adapter.store_text(row[field])
    # 官方任务的要求和接口说明也是题目的一部分，不能在转换时丢弃。
    for field, heading in (
        ("requirements", "Requirements"),
        ("interface", "Interface"),
    ):
        if isinstance(row.get(field), str) and row[field].strip():
            row["problem_statement"] += "\n\n## " + heading + "\n" + row[field]
    # store_text 是 SDK 提供的准备能力：已有 ArtifactRef 原样传递，文本则通过
    # Bridge 注入的上传接口保存为文件引用；本包不自己实现另一套文件传输。
    row["test_patch"] = adapter.store_text(row["test_patch"])
    # patch 是源格式中的参考修复补丁，不是 Agent 在本次任务中生成的候选补丁。
    # 当前 evaluator 不应用参考补丁；这里只保留可选材料引用。
    reference = row.get("reference_patch", row.get("patch"))
    if reference is not None:
        row["reference_patch"] = adapter.store_text(reference)
    return row
