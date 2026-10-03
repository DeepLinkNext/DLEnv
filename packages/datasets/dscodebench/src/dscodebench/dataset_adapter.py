from copy import deepcopy

from uenv.sdk import DatasetAdapter, PreparedSample, SchemaRegistry

from .models import DscodebenchInput, DscodebenchPrivateData


class DscodebenchAdapter(DatasetAdapter):
    """Normalize source text or existing file references through one entrypoint."""

    def normalize(self, row: dict) -> PreparedSample:
        plan = deepcopy(
            row.get(
                "evaluation_plan",
                {
                    "setup_argv": [],
                    "test_argv": [],
                    "cwd": "/workspace",
                    # One shared deadline for all 200 reference/candidate cases
                    # and comparison, including high-resolution plotting tasks.
                    "timeout_ms": 1800000,
                },
            )
        )
        registry = SchemaRegistry.bundled()
        registry.validate("uenv://schemas/vnext/EvaluationPlan", plan)
        if plan["test_argv"]:
            raise ValueError("DSCODEBENCH_TEST_ARGV_MUST_BE_EMPTY")
        num_tests, test_seed = row.get("num_tests", 200), row.get("test_seed", 42)
        if type(num_tests) is not int or num_tests < 1:
            raise ValueError("DSCODEBENCH_INVALID_NUM_TESTS")
        if type(test_seed) is not int or test_seed < 0:
            raise ValueError("DSCODEBENCH_INVALID_TEST_SEED")
        for key in ("problem_id", "library", "code_problem"):
            if not isinstance(row.get(key), str) or not row[key].strip():
                raise ValueError("DSCODEBENCH_SOURCE_FIELDS_MUST_BE_NONEMPTY_TEXT")
        materials = {}
        assets = []
        for asset in row.get("scoring_assets", []):
            if isinstance(asset, str):
                asset = self.store_file(asset)
            elif isinstance(asset, dict):
                asset = deepcopy(asset)
            else:
                raise TypeError("DSCODEBENCH_SCORING_ASSET_MUST_BE_PATH_OR_ARTIFACT")
            registry.validate("ArtifactRef", asset)
            assets.append(asset)
        for original, normalized in (
            ("test_script", "tests"),
            ("ground_truth_code", "reference_solution"),
        ):
            if original in row and normalized in row:
                raise ValueError("DSCODEBENCH_CONFLICTING_SOURCE_FIELDS")
            value = row.get(original, row.get(normalized))
            if value is None:
                # Reference data is optional for collection-only standardized examples.
                if normalized == "reference_solution":
                    materials[normalized] = None
                    continue
                raise ValueError("DSCODEBENCH_TESTS_REQUIRED")
            if isinstance(value, str) and not value.strip():
                raise ValueError("DSCODEBENCH_SOURCE_FIELDS_MUST_BE_NONEMPTY_TEXT")
            materials[normalized] = self.store_text(value, media_type="text/x-python")
            registry.validate("ArtifactRef", materials[normalized])
        return PreparedSample(
            sample_id=row["problem_id"],
            input=DscodebenchInput(
                instruction=row["code_problem"],
                library=row["library"],
                entry_point=row.get("entry_point", ""),
            ),
            private_data=DscodebenchPrivateData(
                **materials,
                num_tests=num_tests,
                test_seed=test_seed,
                evaluation_plan=plan,
                scoring_assets=assets,
            ),
        )
