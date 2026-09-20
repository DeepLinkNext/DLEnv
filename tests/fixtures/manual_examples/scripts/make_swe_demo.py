"""Create original tiny SWE materials with a real commit and attachment digest.

This is a format/execution demonstration, not an official benchmark sample.
No model call, Docker build, Hub publication or installed-service change occurs.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import tarfile


def create(output, variant):
    output.mkdir(parents=True, exist_ok=False)
    repo = output / "repository"
    repo.mkdir()
    def git(*args):
        return subprocess.check_output(["git", "-c", "core.autocrlf=false", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args], cwd=repo, text=True).strip()
    git("init", "--quiet")
    (repo/"calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    git("add", "calc.py")
    git("-c", "user.name=UEnv example", "-c", "user.email=example@invalid.local", "commit", "--quiet", "-m", "Original demonstration")
    commit = git("rev-parse", "HEAD")
    archive = output/"repository.tar"
    with tarfile.open(archive, "w") as target:
        for child in sorted(repo.iterdir()):
            target.add(child, arcname=child.name)
    digest = "sha256:"+hashlib.sha256(archive.read_bytes()).hexdigest()
    test = "from calc import add\n\ndef test_add():\n    assert add(2, 3) == 5\n"
    hidden = "diff --git a/test_calc.py b/test_calc.py\nnew file mode 100644\n--- /dev/null\n+++ b/test_calc.py\n@@ -0,0 +1,4 @@\n" + "".join("+"+line+"\n" for line in test.splitlines())
    candidate = "diff --git a/calc.py b/calc.py\n--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n"
    row = {
        "instance_id": "uenv-demo-"+variant, "benchmark_variant": variant,
        "repo": "uenv-example/calculator", "base_commit": commit,
        "problem_statement": "Fix calc.py so add(a, b) returns their sum. Current file:\n```python\ndef add(a, b):\n    return a - b\n```\nReturn only an applicable unified diff; no Markdown fence.",
        "workspace_path": "/workspace/repo", "setup_argv": [],
        "runtime_assets": [{"uri":"uenv-hub-file://"+digest,"digest":digest,"size_bytes":archive.stat().st_size,"media_type":"application/x-tar"}],
        "test_patch": hidden, "FAIL_TO_PASS": ["test_calc.py::test_add"], "PASS_TO_PASS": [],
        "evaluation_plan": {"setup_argv":[], "pre_test_argv":[], "test_argv":["python", "-m", "pytest", "-v", "-p", "no:cacheprovider", "test_calc.py"], "cwd":"/workspace/repo", "timeout_ms":120000},
    }
    (output/"source.jsonl").write_text(json.dumps(row,ensure_ascii=False)+"\n", encoding="utf-8")
    # Reference is a maintainer check, deliberately not included in public task input.
    (output/"expected.patch").write_text(candidate,encoding="utf-8")
    return row


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--output",type=Path,required=True)
    p.add_argument("--variant",choices=("lite","verified","smith","pro"),required=True)
    args=p.parse_args()
    row=create(args.output,args.variant)
    print(json.dumps({"source":str(args.output/"source.jsonl"),"artifact":str(args.output/"repository.tar"),"base_commit":row["base_commit"]}))


if __name__ == "__main__":
    main()
