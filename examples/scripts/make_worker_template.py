# 保存为 make_worker_template.py。
import json
import os
from pathlib import Path

root = Path(os.environ["UENV_HOME"])
config = json.loads((root / "config/worker-1.json").read_text())
for key in ("worker_id", "listen", "endpoint", "database", "files", "token_file"):
    config.pop(key, None)
runtime = config["runtime"]
runtime.pop("session_directory", None)
for profile in runtime.get("process_profiles", {}).values():
    profile.pop("cgroup_parent", None)
for engine in ("docker", "podman"):
    if runtime.get(engine):
        runtime[engine].pop("cgroup_parent", None)

template = {
    "config": config,
    "control_resources": {
        "cpu_cores": 1,
        "memory_bytes": 1073741824,
        "disk_bytes": 1073741824,
        "process_limit": 128,
    },
}
(root / "config/worker-template.json").write_text(
    json.dumps(template, indent=2) + "\n", encoding="utf-8"
)
