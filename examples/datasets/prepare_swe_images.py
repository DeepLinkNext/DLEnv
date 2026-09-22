"""Prepare official SWE images and emit the existing full_dataset --runtime-map input."""
import argparse
import hashlib
import importlib.util
import json
from pathlib import Path
import re
import subprocess

from uenv.sdk.runtime_resources import validate_runtime

PRO_HELPER_SHA256 = "d1a858866dd2622c0e37986dd7b86698e5ea53546f30901d1bf0d6ba1b97384f"


def image_name(name, task, pro_source=None):
    instance = task["sample_id"].split("/", 1)[1]
    if name in {"swe_lite", "swe_verified"}:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", instance):
            raise ValueError("Invalid official instance ID")
        # SWE-bench v4.1.0 TestSpec.instance_image_key uses _1776_ for remote images.
        return "swebench/sweb.eval.x86_64." + instance.lower().replace("__", "_1776_") + ":latest"
    if name != "swe_pro" or pro_source is None:
        raise ValueError("SWE-Pro requires --pro-source pointing to the pinned official checkout")
    helper = pro_source / "helper_code/image_uri.py"
    if hashlib.sha256(helper.read_bytes()).hexdigest() != PRO_HELPER_SHA256:
        raise ValueError("Official SWE-Pro image helper differs from the documented version")
    spec = importlib.util.spec_from_file_location("swe_pro_official_image_uri", helper)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.get_dockerhub_image_uri(instance, "jefzda", task["repo"])


def pull(engine, image):
    subprocess.run([engine, "pull", "--platform", "linux/amd64", image], check=True, timeout=1800)


def prepare(prepared, output, engine, pro_source=None):
    if output.exists():
        raise FileExistsError("Keep the previous mapping; choose a new output path")
    report = json.loads((prepared / "report.json").read_text())
    tasks = json.loads((prepared / "runtime-required.json").read_text())
    if not tasks or len(tasks) != report["accepted_count"]:
        raise ValueError("Expected the complete unbound SWE preparation")
    mapping = {}
    for number, task in enumerate(tasks, 1):
        image = image_name(report["name"], task, pro_source)
        pull(engine, image)
        digests = json.loads(subprocess.check_output(
            [engine, "image", "inspect", "--format", "{{json .RepoDigests}}", image], text=True))
        repository = image.rsplit(":", 1)[0]
        matches = {v.removeprefix("docker.io/") for v in digests
                   if v.removeprefix("docker.io/").startswith(repository + "@sha256:")}
        if len(matches) != 1:
            raise ValueError("Could not identify one immutable digest for " + image)
        runtime = validate_runtime({"image": matches.pop()})
        commit = task["base_commit"]
        if not re.fullmatch(r"[0-9a-fA-F]{40}|[0-9a-fA-F]{64}", commit):
            raise ValueError("Expected an exact task commit")
        path = "/app" if report["name"] == "swe_pro" else "/testbed"
        subprocess.run([
            engine, "run", "--rm", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
            "--pids-limit", "64", "--memory", "256m", "--entrypoint", "git",
            runtime["image"], "-c", "safe.directory=" + path, "-C", path,
            "cat-file", "-e", commit + "^{commit}",
        ], check=True, timeout=120)
        if task["sample_id"] in mapping:
            raise ValueError("Duplicate task ID")
        mapping[task["sample_id"]] = runtime
        print(f"images: {number}/{len(tasks)}", flush=True)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8") as stream:
        json.dump(mapping, stream, indent=2)
        stream.write("\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    command = commands.add_parser("prepare")
    command.add_argument("--prepared", required=True, type=Path)
    command.add_argument("--output", required=True, type=Path)
    command.add_argument("--pro-source", type=Path)
    command.add_argument("--engine", choices=["docker", "podman"], default="docker")
    args = parser.parse_args()
    prepare(args.prepared, args.output, args.engine, args.pro_source)
