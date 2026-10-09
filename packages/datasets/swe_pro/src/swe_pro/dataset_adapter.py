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
        from .v2_materials import official_rows
        yield from official_rows(path, DatasetAdapter.read_rows(path))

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
                repo_source_path=row["repo_source_path"],
                runtime_assets=row["runtime_assets"],
                setup_argv=row["setup_argv"],
            ),
            # 测试补丁、测试名单与测试计划不进入上面的公开 input。
            private_data=SweProPrivateData(
                test_patch=row["test_patch"],
                verifier_script=row["verifier_script"],
                verifier_config=row["verifier_config"],
                verifier_hashes=row["verifier_hashes"],
                source_commit=row["source_commit"],
                dataset_revision=row["dataset_revision"],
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


def prepare_row(source, adapter):
    from .v2_materials import SOURCE_COMMIT, DATASET_REVISION, FILES
    import hashlib
    row = deepcopy(source)
    if row.get("dataset_format") != "swe-pro-v2" or row.get("source_commit") != SOURCE_COMMIT or row.get("dataset_revision") != DATASET_REVISION:
        raise ValueError("SWE_PRO_V2_PINNED_SOURCE_REQUIRED")
    if row.get("repo_source_path") not in ("/app", "/testbed"):
        raise ValueError("SWE_PRO_V2_EXPLICIT_REPO_SOURCE_PATH_REQUIRED")
    if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", row["base_commit"]):
        raise ValueError("SWE_REQUIRES_EXACT_BASE_COMMIT")
    runtime = sample_runtime(row)
    if not runtime or not re.search(r"@sha256:[0-9a-f]{64}$", runtime["image"]):
        raise ValueError("SWE_PRO_V2_IMMUTABLE_IMAGE_REQUIRED")
    if row.get("setup_argv") or row.get("setup_cmd") or row.get("runtime_assets") or row.get("evaluation_plan") or row.get("test_cmd"):
        raise ValueError("SWE_PRO_V2_IMMUTABLE_IMAGE_CONFIGURATION_REQUIRED")
    row["workspace_path"] = "/workspace/repo"
    row["runtime_assets"] = []; row["setup_argv"] = []
    row["evaluation_plan"] = {"setup_argv": [], "pre_test_argv": [], "test_argv": ["bash", "/tests/test.sh"], "cwd": "/workspace/repo", "timeout_ms": 3000000}
    config = row["verifier_config"]
    if not isinstance(config, str):
        raise ValueError("SWE_PRO_V2_ORIGINAL_CONFIG_REQUIRED")
    cfg = json.loads(config)
    for canonical, field in (("FAIL_TO_PASS", "fail_to_pass"), ("PASS_TO_PASS", "pass_to_pass")):
        ids = normalize_test_ids(cfg[field])
        if normalize_test_ids(row[canonical]) != ids:
            raise ValueError("SWE_PRO_V2_CONFIG_TEST_IDS_MISMATCH")
        row[canonical] = ids
    if not row["FAIL_TO_PASS"]:
        raise ValueError("SWE_EXPECTED_TESTS_REQUIRED")
    normalize_test_ids(cfg["selected_test_files_to_run"])
    for field, filename in FILES.items():
        value = row[field]
        if not isinstance(value, str) or hashlib.sha256(value.encode("utf-8")).hexdigest() != row["verifier_hashes"].get(filename):
            raise ValueError("SWE_PRO_V2_ORIGINAL_FILE_HASH_MISMATCH:" + filename)
        row[field] = adapter.store_text(value)
    if row.get("reference_patch") is not None:
        row["reference_patch"] = adapter.store_text(row["reference_patch"])
    return row
