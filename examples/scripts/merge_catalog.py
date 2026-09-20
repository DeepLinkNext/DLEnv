"""Merge verified package/backend metadata through the SDK installation boundary."""
import json
import os
from pathlib import Path
from uenv.sdk.package_release import merge_catalogs

root = Path(os.environ["UENV_HOME"])
fragments = [json.loads((root / "index" / name).read_text(encoding="utf-8"))
             for name in ("gsm8k.json", "plain.json", "arithmetic.json", "workspace.json", "backends.index.json")]
result = merge_catalogs(*fragments)
with (root / "config/catalog.json").open("x", encoding="utf-8") as output:
    output.write(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
