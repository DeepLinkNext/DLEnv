"""发布前锁定官方任务分支和镜像；不下载镜像、不运行 Agent。"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import subprocess
import urllib.parse
import urllib.request

def source_rows(path):
    """Read official materials outside the UEnv publication environment."""
    if Path(path).suffix.lower() == ".parquet":
        import pyarrow.parquet as parquet
        for batch in parquet.ParquetFile(path).iter_batches():
            yield from batch.to_pylist()
    else:
        with Path(path).open(encoding="utf-8") as stream:
            for line in stream:
                if line.strip():
                    yield json.loads(line)


def resolve_image(image):
    repository, sep, tag = image.partition(":")
    if not re.fullmatch(r"[a-z0-9_.-]+/[a-z0-9_.-]+", repository):
        raise ValueError("SWE_SMITH_EXPECTS_DOCKER_HUB_IMAGE")
    tag = tag if sep else "latest"
    query = urllib.parse.urlencode({"service": "registry.docker.io", "scope": f"repository:{repository}:pull"})
    with urllib.request.urlopen("https://auth.docker.io/token?" + query, timeout=30) as response:
        token = json.load(response)["token"]
    request = urllib.request.Request(
        f"https://registry-1.docker.io/v2/{repository}/manifests/{urllib.parse.quote(tag, safe='')}",
        method="HEAD", headers={"Authorization": "Bearer " + token,
            "Accept": "application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json, application/vnd.docker.distribution.manifest.v2+json"})
    with urllib.request.urlopen(request, timeout=30) as response:
        digest = response.headers["Docker-Content-Digest"]
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise ValueError("SWE_SMITH_INVALID_IMAGE_DIGEST")
    return repository + "@" + digest


def resolve_repository(item):
    repo, requested = item
    if not re.fullmatch(r"swesmith/[A-Za-z0-9_.-]+", repo):
        raise ValueError("SWE_SMITH_UNKNOWN_REPOSITORY")
    result = subprocess.run([
        "git", "-c", "credential.helper=", "-c", "credential.interactive=false",
        "ls-remote", "--heads", "https://github.com/" + repo + ".git"],
        capture_output=True, text=True, check=True, timeout=120,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"})
    refs = {line.split()[1].removeprefix("refs/heads/"): line.split()[0]
            for line in result.stdout.splitlines()}
    missing = requested["instances"] - refs.keys()
    if missing:
        raise ValueError(f"SWE_SMITH_MISSING_TASK_BRANCHES: {repo}: {len(missing)}")
    return repo, {"commits": {key: refs[key] for key in sorted(requested["instances"])},
                  "images": {image: resolve_image(image) for image in sorted(requested["images"])}}


def prepare_source(paths, *, source_revision, output):
    repositories = {}
    accepted = excluded = 0
    for path in paths:
        for row in source_rows(path):
            if not isinstance(row.get("problem_statement"), str) or not row["problem_statement"].strip():
                excluded += 1
                continue
            requested = repositories.setdefault(row["repo"], {"images": set(), "instances": set()})
            requested["images"].add(row["image_name"])
            if row["instance_id"] in requested["instances"]:
                raise ValueError("SWE_SMITH_DUPLICATE_INSTANCE")
            requested["instances"].add(row["instance_id"])
            accepted += 1
    with ThreadPoolExecutor(max_workers=4) as pool:
        resolved = dict(pool.map(resolve_repository, repositories.items()))
    lock = {"source_revision": source_revision, "subset": "with-problem-statement",
            "sample_count": accepted, "excluded_empty_problem_statement": excluded,
            "repositories": resolved}
    output = Path(output)
    temporary = output.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(lock, ensure_ascii=False, indent=2) + "\n")
    temporary.replace(output)
    return lock


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sources", nargs="+", type=Path)
    parser.add_argument("--source-revision", required=True, help="官方数据版本，仅用于来源记录")
    parser.add_argument("--output", required=True, type=Path, help="输出 uenv-source-lock.json，放在源 Parquet 同目录")
    args = parser.parse_args()
    lock = prepare_source(args.sources, source_revision=args.source_revision, output=args.output)
    print(f"已锁定 {lock['sample_count']} 条有题目样本；原始文件未修改。")


if __name__ == "__main__":
    main()
