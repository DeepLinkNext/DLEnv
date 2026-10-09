import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
import pytest
from swe_pro.dataset_adapter import SweProAdapter, prepare_row
from swe_pro.models import SweProInput, SweProPrivateData
from swe_pro.scorer import _run_swe, grade_official_report
from swe_pro.repository import _prepare
from swe_pro.v2_materials import SOURCE_COMMIT, DATASET_REVISION, FILES

class Adapter(SweProAdapter):
    def store_text(self, value):
        content = value.encode()
        return {"uri": "reference/" + hashlib.sha256(content).hexdigest(), "digest": "sha256:" + hashlib.sha256(content).hexdigest(), "size_bytes": len(content), "media_type": "text/plain"}

def row():
    values = {key: "original " + name for key, name in FILES.items()}
    values["verifier_config"] = json.dumps({"fail_to_pass": "['test_fix']", "pass_to_pass": [], "selected_test_files_to_run": "['test.py']"})
    return dict(values, instance_id="demo", repo="example/repo", base_commit="1" * 40, problem_statement="Official instruction", dataset_format="swe-pro-v2", source_commit=SOURCE_COMMIT, dataset_revision=DATASET_REVISION, repo_source_path="/testbed", runtime={"image": "ghcr.io/example/image@sha256:" + "a" * 64}, FAIL_TO_PASS=["test_fix"], PASS_TO_PASS=[], verifier_hashes={name: hashlib.sha256(values[key].encode()).hexdigest() for key, name in FILES.items()})

def test_adapter_contract():
    sample = Adapter().normalize(row())
    assert isinstance(sample.input, SweProInput)
    assert isinstance(sample.private_data, SweProPrivateData)
    assert sample.input.repo_source_path == "/testbed"
    assert sample.input.instruction == "Official instruction"
    assert "verifier_script" not in sample.input.model_dump()
    assert sample.private_data.evaluation_plan["test_argv"] == ["bash", "/tests/test.sh"]
    assert sample.private_data.evaluation_plan["timeout_ms"] == 3000000

@pytest.mark.parametrize("field,value,error", [("dataset_format", "v1", "PINNED_SOURCE"), ("repo_source_path", "/guess", "SOURCE_PATH"), ("source_commit", "0" * 40, "PINNED_SOURCE"), ("verifier_script", "changed", "HASH_MISMATCH"), ("test_cmd", "legacy", "IMMUTABLE_IMAGE_CONFIGURATION")])
def test_rejects_unproven_or_legacy_inputs(field, value, error):
    data = row(); data[field] = value
    with pytest.raises(ValueError, match=error): prepare_row(data, Adapter())

def test_mutable_image_rejected():
    data = row(); data["runtime"]["image"] = "ghcr.io/example/image:latest"
    with pytest.raises(ValueError, match="IMMUTABLE_IMAGE_REQUIRED"): prepare_row(data, Adapter())

def test_original_config_keeps_python_literal_bytes():
    data = row(); raw = data["verifier_config"]
    prepared = prepare_row(data, Adapter())
    assert prepared["verifier_config"]["digest"] == "sha256:" + hashlib.sha256(raw.encode()).hexdigest()


def test_official_union_of_passed_names():
    report = {"tests": [{"name": "test_fix", "status": "FAILED"}, {"name": "test_fix", "status": "PASSED"}]}
    assert grade_official_report(report, ["test_fix"], [])["success"]
    assert not grade_official_report({"tests": []}, ["test_fix"], [])["success"]

class Model:
    def __init__(self, data): self.data = data
    def model_dump(self): return self.data

class Sandbox:
    def __init__(self, report=True, reward="1", exit_code=0):
        self.files = {}; self.bindings = None; self.report = report; self.reward = reward; self.exit_code = exit_code
    def write_file(self, name, value): self.files[name] = value
    def read_file(self, name): return self.files[name]
    def configure_bindings(self, bindings):
        assert set(self.files) >= {"/workspace/.uenv-pro-tests/" + name for name in FILES.values()}
        self.bindings = bindings
    def run(self, argv, *args, **kwargs):
        if argv == ["bash", "/tests/test.sh"]:
            assert self.bindings
            if self.report: self.files["/workspace/.uenv-pro-logs/output.json"] = json.dumps({"tests": [{"name": "test_fix", "status": "PASSED"}]}).encode()
            self.files["/workspace/.uenv-pro-logs/reward.txt"] = self.reward.encode()
            return {"exit_code": self.exit_code, "stdout": b"", "stderr": b""}
        return {"exit_code": 0, "stdout": b"", "stderr": b""}

def request_and_scorer():
    data = row(); prepared = prepare_row(data, Adapter())
    refs = {prepared[key]["uri"]: data[key].encode() for key in FILES}
    request = SimpleNamespace(private_data=Model({**prepared, "fail_to_pass": ["test_fix"], "pass_to_pass": []}), task=SimpleNamespace(input=Model(prepared)), final_answer=[{"kind": "text", "text": ""}])
    scorer = SimpleNamespace(read_artifact=lambda ref: refs[ref["uri"]])
    return request, scorer, data

def test_original_bytes_and_explicit_bindings():
    request, scorer, data = request_and_scorer(); sandbox = Sandbox()
    result = _run_swe(request, scorer, sandbox)
    assert result["success"]
    assert sandbox.bindings[0] == {"source": "repo", "destination": "/testbed"}
    for key, name in FILES.items(): assert sandbox.files["/workspace/.uenv-pro-tests/" + name] == data[key].encode()

def test_missing_report_is_error_not_zero():
    request, scorer, _ = request_and_scorer()
    result = _run_swe(request, scorer, Sandbox(report=False, reward="0", exit_code=1))
    assert result["status"] == "error"
    assert result["success"] is None


def test_protocol_mismatch_is_error():
    request, scorer, _ = request_and_scorer()
    result = _run_swe(request, scorer, Sandbox(reward="0", exit_code=1))
    assert result["status"] == "error"


def test_real_git_pristine_copy_preserves_image_dependencies(tmp_path, monkeypatch):
    image = tmp_path / "image"; image.mkdir()
    subprocess.run(["git", "init", "-q", str(image)], check=True)
    subprocess.run(["git", "-C", str(image), "config", "user.email", "fixture@example.invalid"], check=True)
    subprocess.run(["git", "-C", str(image), "config", "user.name", "Fixture"], check=True)
    (image / "code.py").write_text("pristine")
    (image / ".gitignore").write_text("dependency/\n")
    subprocess.run(["git", "-C", str(image), "add", "."], check=True)
    subprocess.run(["git", "-C", str(image), "commit", "-qm", "base"], check=True)
    base = subprocess.check_output(["git", "-C", str(image), "rev-parse", "HEAD"], text=True).strip()
    (image / "dependency").mkdir(); (image / "dependency" / "cache").write_text("installed")
    workspace = tmp_path / "workspace"; workspace.mkdir(); monkeypatch.chdir(workspace)
    data = {"workspace_path": str(workspace / "repo"), "repo_source_path": str(image), "base_commit": base, "setup_argv": []}
    _prepare({"input": data, "archives": []})
    (workspace / "repo/code.py").write_text("candidate")
    assert (image / "code.py").read_text() == "pristine"
    assert (workspace / "repo/dependency/cache").read_text() == "installed"
