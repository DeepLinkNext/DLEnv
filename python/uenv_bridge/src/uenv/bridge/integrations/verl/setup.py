"""Apply/check native AgentLoop and checkpoint compatibility fixes for VeRL 0.7.1.

Only exact known source files are accepted. No import-time monkeypatches or
silent adaptation to another VeRL version. Run before starting Ray workers.
"""
import argparse
import hashlib
from importlib.resources import files
import json
from pathlib import Path
import os


def configure(source, *, check=False):
    spec = json.loads(files("uenv.bridge.integrations.verl").joinpath("compat.json").read_text())
    source = Path(source).resolve()
    pending = []
    for name, change in spec["files"].items():
        path = source / name
        content = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(content.encode()).hexdigest()
        if digest == change["after_sha256"]:
            continue
        if digest == change["before_sha256"]:
            start = 0
        elif digest in change.get("previous_replacements", {}):
            start = change["previous_replacements"][digest]
        else:
            raise ValueError(f"Unsupported or locally modified VeRL source: {name}; expected {spec['commit']}")
        for old, new in change["replacements"][start:]:
            if content.count(old) != 1:
                raise ValueError(f"Ambiguous VeRL patch: {name}")
            content = content.replace(old, new)
        compile(content, str(path), "exec")
        if hashlib.sha256(content.encode()).hexdigest() != change["after_sha256"]:
            raise ValueError(f"VeRL compatibility result hash mismatch: {name}")
        pending.append((path, content))
    if check and pending:
        raise ValueError("VeRL compatibility patch is not installed; run without --check")
    # Every source hash is checked before the first write. An interrupted run
    # can be repeated: both original and already-patched files are accepted.
    for path, content in pending:
        temporary = path.with_suffix(".uenv-new")
        temporary.write_text(content, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    return len(pending)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="VeRL source root containing verl/")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    count = configure(args.source, check=args.check)
    print(f"VeRL 0.7.1 native UEnv integration ready ({count} files updated)")


if __name__ == "__main__":
    main()
