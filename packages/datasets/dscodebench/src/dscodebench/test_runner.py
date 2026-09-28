#!/usr/bin/env python3
"""DSCodeBench official-style single-problem test runner (adapted from run_test.py).

Upstream batch evaluator: ShuyinOuyang/DSCodeBench
`benchmark_construction_evaluation/run_test.py`.

This module exposes a *single-problem* API suitable for UEnv CodeEnv episodes:
generate tests via `test_case_input_generator`, execute ground-truth then
candidate, compare outputs.
"""

from __future__ import annotations

import ast
from contextlib import contextmanager
import json
import math
import os
import re
import tempfile
from typing import Any


def extract_code(text: str) -> str:
    blocks = re.findall(r"```(?:[\w]+)?\n(.*?)```", text, re.DOTALL)
    return blocks[0] if blocks else text


def classify_code_ast(code: str) -> dict[str, Any]:
    classified: dict[str, Any] = {
        "imports": [],
        "functions": {},
        "classes": {},
        "class_methods": {},
        "others": "",
    }
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return classified
    for node in tree.body:
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            classified["imports"].append(ast.unparse(node))
        elif isinstance(node, ast.ClassDef):
            classified["classes"][node.name] = ast.unparse(node)
            for inside in node.body:
                if isinstance(inside, ast.FunctionDef):
                    classified["class_methods"][f"{node.name}.{inside.name}"] = (
                        ast.unparse(inside)
                    )
                elif isinstance(inside, ast.AsyncFunctionDef):
                    classified["class_methods"][f"{node.name}.async_{inside.name}"] = (
                        ast.unparse(inside)
                    )
        elif isinstance(node, ast.FunctionDef):
            classified["functions"][node.name] = ast.unparse(node)
        elif isinstance(node, ast.AsyncFunctionDef):
            classified["functions"][node.name] = ast.unparse(node)
        else:
            classified["others"] += ast.unparse(node) + "\n"
    return classified


def extract_imports(code: str) -> list[tuple[str, str]]:
    imports: list[tuple[str, str]] = []
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return imports
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.append((alias.name, alias.asname or alias.name))
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                imports.append((f"{module}.{alias.name}", alias.asname or alias.name))
    return imports


def get_library_from_code(code: str) -> list[tuple[str, str]]:
    classified = classify_code_ast(code)
    libs: list[tuple[str, str]] = []
    for import_line in classified["imports"]:
        libs += extract_imports(import_line.strip())
    return libs


def get_main_function_name_and_parameter_count_brief(
    code: str,
) -> tuple[str | None, int | None]:
    try:
        tree = ast.parse(code)
        functions = [
            node
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        ]
        if not functions:
            return None, None
        last = functions[-1]
        return last.name, len(last.args.args)
    except SyntaxError:
        return None, None


def add_random_seed_code(import_libs: list[tuple[str, str]], random_seed: int) -> str:
    random_seed_code = ""
    for import_lib in import_libs:
        name = import_lib[0]
        if "random" in name:
            random_seed_code += f"import random\nrandom.seed({random_seed})\n"
        elif name in [
            "numpy",
            "pandas",
            "scipy",
            "matplotlib",
            "matplotlib.pyplot",
            "seaborn",
        ]:
            random_seed_code += f"import numpy as np\nnp.random.seed({random_seed})\n"
        elif "torch" in name:
            random_seed_code += (
                "import random\nimport numpy as np\nimport torch\n"
                f"torch.manual_seed({random_seed})\n"
                f"random.seed({random_seed})\n"
                f"np.random.seed({random_seed})\n"
            )
        elif name.split(".", 1)[0] in ["tensorflow", "keras"]:
            random_seed_code += (
                "import tensorflow as tf\nimport random\nimport numpy as np\n"
                f"tf.random.set_seed({random_seed})\n"
                f"random.seed({random_seed})\n"
                f"np.random.seed({random_seed})\n"
            )
    return random_seed_code


def add_random_seed_into_functions(code: str, random_seed: int) -> str:
    class AddRandomStateTransformer(ast.NodeTransformer):
        def __init__(self) -> None:
            self.api_list = [
                "RatioUniforms",
                "RandomForestClassifier",
                "RandomForestRegressor",
                "KFold",
                "StratifiedKFold",
                "LinearSVC",
                "MLPRegressor",
                "train_test_split",
                "make_regression",
                "make_classification",
            ]

        def visit_Call(self, node: ast.Call) -> ast.AST:
            self.generic_visit(node)
            for randomness_api in self.api_list:
                match = (
                    isinstance(node.func, ast.Name) and node.func.id == randomness_api
                ) or (
                    isinstance(node.func, ast.Attribute)
                    and node.func.attr == randomness_api
                )
                if not match:
                    continue
                if randomness_api in ("KFold", "StratifiedKFold"):
                    shuffle_exist = False
                    for keyword in node.keywords:
                        if keyword.arg == "shuffle":
                            keyword.value = ast.Constant(value=True)
                            shuffle_exist = True
                        if keyword.arg == "random_state":
                            keyword.value = ast.Constant(value=random_seed)
                            break
                    else:
                        if not shuffle_exist:
                            node.keywords.append(
                                ast.keyword(
                                    arg="shuffle", value=ast.Constant(value=True)
                                )
                            )
                        node.keywords.append(
                            ast.keyword(
                                arg="random_state",
                                value=ast.Constant(value=random_seed),
                            )
                        )
                else:
                    for keyword in node.keywords:
                        if keyword.arg == "random_state":
                            keyword.value = ast.Constant(value=random_seed)
                            break
                    else:
                        node.keywords.append(
                            ast.keyword(
                                arg="random_state",
                                value=ast.Constant(value=random_seed),
                            )
                        )
            return node

    try:
        tree = ast.parse(code)
        tree = AddRandomStateTransformer().visit(tree)
        ast.fix_missing_locations(tree)
        return ast.unparse(tree)
    except Exception:
        return code


def add_matplotlib_agg(code: str) -> str:
    lines = code.splitlines()
    result: list[str] = []
    added_agg = False
    for line in lines:
        result.append(line)
        if "matplotlib" in line and "import" in line and not added_agg:
            result.append("import matplotlib\nmatplotlib.use('Agg')")
            added_agg = True
    return "\n".join(result)


def get_additional_code(
    code: str,
    is_matplotlib_or_seaborn: bool,
    test_case_number: int = 0,
    *,
    generate_inputs: bool = True,
    execution_seed_code: str = "",
) -> str:
    n = "" if test_case_number == 0 else str(test_case_number)
    main_function_name, function_parameter_count = (
        get_main_function_name_and_parameter_count_brief(code)
    )
    if main_function_name is None:
        raise ValueError("no top-level function found in candidate/ground-truth code")

    prepare_inputs = (
        f"test_cases = list(test_case_input_generator({n}))" if generate_inputs else ""
    )
    # Input generation consumes randomness only in the reference process.
    # Reset execution seeds after that phase so identical programs see the same
    # random stream, whether inputs were generated or supplied from reference.
    prepare_inputs += "\n" + execution_seed_code
    if is_matplotlib_or_seaborn:
        call = (
            f"{main_function_name}(test_cases[i])"
            if function_parameter_count is None or function_parameter_count <= 2
            else f"{main_function_name}(*test_cases[i])"
        )
        return f"""
{prepare_inputs}
def _uenv_outputs():
    for i in range(len(test_cases)):
        {call}
        yield _uenv_read_plot_image("output.png")
outputs = _uenv_outputs()
"""

    if function_parameter_count == 1:
        return f"""
{prepare_inputs}
def _uenv_outputs():
    for i in range(len(test_cases)):
        yield {main_function_name}(test_cases[i])
outputs = _uenv_outputs()
"""
    return f"""
{prepare_inputs}
def _uenv_outputs():
    for i in range(len(test_cases)):
        yield {main_function_name}(*test_cases[i])
outputs = _uenv_outputs()
"""


def prepare_exec_code(
    code: str,
    test_case_script: str,
    *,
    is_ground_truth_code: bool = True,
    random_seed: int = 42,
    is_matplotlib_or_seaborn: bool = False,
    test_case_number: int = 0,
) -> str:
    import_libs = get_library_from_code(code)
    try:
        code = add_random_seed_into_functions(code, random_seed)
    except Exception:
        pass
    code = add_matplotlib_agg(code)
    test_case_script = add_random_seed_into_functions(test_case_script, random_seed)
    if is_ground_truth_code:
        import_libs += get_library_from_code(test_case_script)
    import_libs = list(set(import_libs))
    random_seed_code = add_random_seed_code(import_libs, random_seed)
    additional_code = get_additional_code(
        code,
        is_matplotlib_or_seaborn,
        test_case_number,
        generate_inputs=is_ground_truth_code,
        execution_seed_code=random_seed_code,
    )
    return (
        code
        + "\n\n"
        + test_case_script
        + "\n\n"
        + random_seed_code
        + "\n\n"
        + additional_code
    )


@contextmanager
def execute_cases(
    exec_code: str, test_case_input_list: list[Any] | None = None
):
    """Yield inputs before execution and lazy outputs in their working directory.

    The reference entrypoint serializes these inputs before consuming outputs.
    Candidates receive a private deserialized copy in a separate process, so
    duplicating the entire input collection here adds no isolation.
    """
    if __package__:
        from .value_codec import read_plot_image
    else:
        from value_codec import read_plot_image
    local_namespace: dict[str, Any] = {"_uenv_read_plot_image": read_plot_image}
    if test_case_input_list is not None:
        local_namespace["test_cases"] = test_case_input_list
    with tempfile.TemporaryDirectory(prefix="uenv-dscode-") as tmp_dir:
        old_dir = os.getcwd()
        try:
            os.chdir(tmp_dir)
            exec(exec_code, local_namespace)  # noqa: S102 — intentional test execution
            outputs = local_namespace["outputs"]
            inputs = local_namespace["test_cases"]
            yield inputs, outputs
        finally:
            outputs = local_namespace.get("outputs")
            if outputs is not None:
                outputs.close()
            os.chdir(old_dir)


def evaluate_isolated(
    ground_truth_code: str,
    test_solution_code: str,
    test_case_script: str,
    *,
    is_matplotlib_or_seaborn: bool = False,
    test_case_number: int = 200,
    random_seed: int = 42,
    run_program=None,
) -> list[int]:
    if not callable(run_program):
        raise ValueError("Worker isolated grading program runner required")
    from importlib.resources import files as package_files
    from collections import ChainMap
    from .exchange import rename_stream, write_stream

    source = package_files(__package__)
    files = {
        name: source.joinpath(name).read_text(encoding="utf-8")
        for name in ("program.py", "test_runner.py", "value_codec.py", "exchange.py")
    }

    def execute(request, expected, payload=None, streams=()):
        output = run_program(
            argv=["python3", "/workspace/program.py", "/workspace/request.json", "/workspace/result.json"],
            files=ChainMap({"request.json": json.dumps(request, allow_nan=False)}, payload or {}, files),
            output_files=["result.json"],
            output_streams=streams,
        )
        if output["exit_code"]:
            raise ValueError("Grading program failed: " + output["stderr"][-4096:])
        result = json.loads(output["output_files"]["result.json"])
        if not isinstance(result, dict) or set(result) != expected:
            raise ValueError("Invalid grading program output")
        return result, output["output_files"]

    reference, reference_files = execute(
        {
            "mode": "reference",
            "code": ground_truth_code,
            "test_script": test_case_script,
            "num_tests": test_case_number,
            "seed": random_seed,
            "is_plot": is_matplotlib_or_seaborn,
        },
        {"count"},
        streams=("inputs", "outputs"),
    )
    if type(reference["count"]) is not int or reference["count"] <= 0:
        raise ValueError("ground-truth produced no outputs")
    try:
        _, candidate_files = execute(
            {
                "mode": "candidate",
                "code": test_solution_code,
                "seed": random_seed,
                "is_plot": is_matplotlib_or_seaborn,
            },
            {"count"},
            payload=rename_stream(reference_files, "inputs", "inputs"),
            streams=("outputs",),
        )
    except (ValueError, KeyError, FileNotFoundError):
        # Candidate crashes and forged reports are wrong answers. Reference
        # failures remain test execution errors; never change either into a reward.
        candidate_files = {}
        write_stream([], candidate_files.__setitem__, "outputs")
    comparison, _ = execute(
        {"mode": "compare"},
        {"flags"},
        payload=ChainMap(rename_stream(reference_files, "outputs", "reference"),
                         rename_stream(candidate_files, "outputs", "candidate")),
    )
    flags = comparison["flags"]
    if not isinstance(flags, list) or any(
        type(v) is not int or v not in (0, 1) for v in flags
    ):
        raise ValueError("Invalid comparison output")
    return flags


def _allclose(a: Any, b: Any) -> bool:
    try:
        import numpy as np

        if (type(a) is np.ndarray and type(b) is np.ndarray
                and a.dtype == np.uint8 and b.dtype == np.uint8 and a.shape == b.shape):
            # For uint8, the default allclose tolerance is at most 0.00255001,
            # below the smallest nonzero difference (1). Compare bounded chunks
            # exactly rather than allocating whole-image float temporaries.
            chunks = np.nditer(
                [a, b], flags=["external_loop", "buffered", "zerosize_ok"],
                op_flags=[["readonly"], ["readonly"]], buffersize=1024 * 1024,
            )
            return all(np.array_equal(left, right) for left, right in chunks)
        return bool(np.allclose(a, b, equal_nan=True))
    except Exception:
        return False


def _as_bool_equal(eq: Any) -> bool:
    """Convert equality results to a scalar bool without ambiguous truth-value errors."""
    if isinstance(eq, bool):
        return eq
    try:
        import numpy as np

        if isinstance(eq, np.ndarray):
            return bool(eq.all()) if eq.size else True
        if isinstance(eq, np.generic):
            return bool(eq.item())
    except ImportError:
        pass
    try:
        import pandas as pd

        if isinstance(eq, (pd.Series, pd.DataFrame, pd.Index)):
            return bool(eq.all().all() if isinstance(eq, pd.DataFrame) else eq.all())
    except Exception:
        return False
    try:
        return bool(eq)
    except Exception:
        return False


def values_equal(result: Any, ans: Any) -> bool:
    """Compare test outputs; heavy libs are optional."""
    try:
        if __package__:
            from .value_codec import ScientificValue
        else:
            from value_codec import ScientificValue

        if isinstance(result, ScientificValue) or isinstance(ans, ScientificValue):
            if not isinstance(result, ScientificValue) or not isinstance(ans, ScientificValue) or result.kind != ans.kind:
                return False
            if result.kind in ("lightgbm_booster", "keras_model", "scipy_record", "sklearn_estimator"):
                return _as_bool_equal(result.value == ans.value)
            return values_equal(result.value, ans.value)
        if isinstance(result, tuple):
            if not isinstance(ans, tuple) or len(result) != len(ans):
                return False
            return all(values_equal(result[i], ans[i]) for i in range(len(result)))
        if isinstance(result, list):
            if not isinstance(ans, list) or len(result) != len(ans):
                return False
            return all(values_equal(result[i], ans[i]) for i in range(len(result)))
        if isinstance(result, dict):
            if not isinstance(ans, dict) or set(result) != set(ans):
                return False
            return all(values_equal(result[k], ans[k]) for k in result)

        try:
            import numpy as np

            if isinstance(result, np.ndarray) or isinstance(ans, np.ndarray):
                return _allclose(result, ans)
            if isinstance(result, np.ma.MaskedArray) or isinstance(
                ans, np.ma.MaskedArray
            ):
                return bool(np.ma.allclose(result, ans))
        except ImportError:
            pass

        try:
            import pandas as pd

            if isinstance(result, pd.DataFrame) or isinstance(ans, pd.DataFrame):
                pd.testing.assert_frame_equal(result, ans)
                return True
            if isinstance(result, pd.Series) or isinstance(ans, pd.Series):
                pd.testing.assert_series_equal(result, ans, check_names=False)
                return True
        except Exception:
            module = getattr(type(result), "__module__", "") or ""
            if "pandas" in module:
                return False

        try:
            import torch

            if isinstance(result, torch.Tensor):
                return bool(torch.allclose(result, ans, equal_nan=True))
        except Exception:
            if "torch" in type(result).__module__:
                return False

        if isinstance(result, float) or isinstance(ans, float):
            if result is None or ans is None:
                return result is ans
            if math.isnan(result) and math.isnan(ans):
                return True
            return math.isclose(float(result), float(ans), rel_tol=1e-6, abs_tol=1e-8)

        return _as_bool_equal(result == ans)
    except Exception:
        return False


def evaluate_outputs(
    ground_truth_outputs: list[Any], solution_outputs: list[Any]
) -> list[int]:
    if not ground_truth_outputs:
        return []
    # A candidate must return exactly one output per reference case. Comparing
    # only the shorter prefix previously accepted missing or extra outputs.
    n = max(len(ground_truth_outputs), len(solution_outputs))
    results: list[int] = []
    for i in range(n):
        results.append(
            int(
                i < len(solution_outputs)
                and i < len(ground_truth_outputs)
                and values_equal(solution_outputs[i], ground_truth_outputs[i])
            )
        )
    return results


def _classify_test_execution_error(error: str | None) -> str | None:
    if not error:
        return None
    lower = error.lower()
    if any(
        key in lower
        for key in (
            "modulenotfounderror",
            "no module named",
            "importerror",
            "cannot import name",
        )
    ):
        return "dependency_error"
    if "candidate produced no outputs" in lower:
        return "candidate_runtime_error"
    if "some tests failed" in lower:
        return "wrong_answer"
    if "test_execution exec failed" in lower or "ground-truth produced no outputs" in lower:
        return "test_execution_error"
    if "empty candidate" in lower:
        return "candidate_runtime_error"
    return "test_execution_error"


def evaluate_problem(
    *,
    ground_truth_code: str,
    candidate_code: str,
    test_script: str,
    num_tests: int = 200,
    random_seed: int = 42,
    run_program=None,
) -> dict[str, Any]:
    """Run official-style evaluation for one DSCodeBench problem."""
    is_plot = "output.png" in ground_truth_code
    candidate_code = extract_code(candidate_code).strip() or candidate_code

    def _fail(
        error: str,
        *,
        tests_run: int = 0,
        tests_passed: int = 0,
        error_category: str | None = None,
    ) -> dict[str, Any]:
        return {
            "passed": False,
            "tests_run": tests_run,
            "tests_passed": tests_passed,
            "error": error,
            "error_category": error_category or _classify_test_execution_error(error),
        }

    if not candidate_code.strip():
        return _fail("empty candidate code", error_category="candidate_runtime_error")
    if not ground_truth_code.strip():
        return _fail("empty ground_truth_code", error_category="test_execution_error")
    if "test_case_input_generator" not in test_script:
        return _fail(
            "test_script missing test_case_input_generator",
            error_category="test_execution_error",
        )

    try:
        flags = evaluate_isolated(
            ground_truth_code,
            candidate_code,
            test_script,
            is_matplotlib_or_seaborn=is_plot,
            test_case_number=num_tests,
            random_seed=random_seed,
            run_program=run_program,
        )
    except Exception as exc:  # noqa: BLE001
        return _fail(f"test_execution exec failed: {exc}")

    if not flags:
        return _fail("ground-truth produced no outputs (syntax/runtime error?)")
    tests_run = len(flags)
    tests_passed = sum(flags)
    passed = tests_run > 0 and tests_passed == tests_run
    return {
        "passed": passed,
        "tests_run": tests_run,
        "tests_passed": tests_passed,
        "error": None if passed else "some tests failed",
        "error_category": None if passed else "wrong_answer",
    }
