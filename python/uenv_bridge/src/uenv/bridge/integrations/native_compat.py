"""Apply exact-source native compatibility fixes before framework workers start."""
import hashlib
import os
from pathlib import Path


def configure(source, spec, *, framework, check=False):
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
            raise ValueError(f"Unsupported or locally modified {framework} source: {name}; expected {spec['commit']}")
        for old, new in change["replacements"][start:]:
            if content.count(old) != 1:
                raise ValueError(f"Ambiguous {framework} patch: {name}")
            content = content.replace(old, new)
        compile(content, str(path), "exec")
        if hashlib.sha256(content.encode()).hexdigest() != change["after_sha256"]:
            raise ValueError(f"{framework} compatibility result hash mismatch: {name}")
        pending.append((path, content))
    if check and pending:
        raise ValueError(f"{framework} compatibility patch is not installed; run without --check")
    # Every source hash is checked before the first write. An interrupted run
    # can be repeated: both original and already-patched files are accepted.
    for path, content in pending:
        temporary = path.with_suffix(".uenv-new")
        temporary.write_text(content, encoding="utf-8", newline="\n")
        os.replace(temporary, path)
    return len(pending)
