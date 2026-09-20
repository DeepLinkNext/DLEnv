# 保存为 make_locations.py。
import json
import os
from pathlib import Path
from uenv.sdk.hub import package_installation

root = Path(os.environ["UENV_HOME"])
locations = []
for name in ("gsm8k", "plain", "arithmetic", "workspace"):
    component = json.loads((root / f"components/{name}.json").read_text())
    digest = component["digest"].removeprefix("sha256:")
    locations.append(package_installation(
        root / f"bundles/{name}",
        component,
        runtime_directory=f"/packages/{digest}",
        native_profiles=["tutorial"] if name == "gsm8k" else [],
    ))
with (root / "config/locations.json").open("x", encoding="utf-8") as output:
    output.write(json.dumps(locations, indent=2) + "\n")
