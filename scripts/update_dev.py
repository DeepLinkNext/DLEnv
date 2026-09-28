"""Build current source and update an existing local test deployment."""

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

import build_release
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from deploy.installer.state import safe_home
from deploy.installer.release import release_directory
from deploy.installer.release_files import file_digest, read_checksums

ROOT = Path(__file__).resolve().parents[1]


def build_inputs(release, destination):
    """Reuse verified interpreter and sandbox launcher inputs from the release."""
    expected = read_checksums(release)
    names = [name for name in expected if name.startswith("runtime/python/")]
    if "runtime/python/bin/python3" not in names:
        raise ValueError("Installed release does not contain reusable build Python")
    launchers = [name for name in expected if name.startswith("runtime/bubblewrap/") and Path(name).name == "bwrap"]
    if len(launchers) != 1:
        raise ValueError("Installed release does not contain one reusable bubblewrap")
    for name in names + launchers + ["runtime/provenance.json"]:
        path = release / name
        if not path.is_file() or path.resolve() != path or file_digest(path) != expected.get(name):
            raise ValueError("Installed build input was modified: " + name)
    with tarfile.open(destination, "w:gz") as archive:
        for name in sorted(names):
            archive.add(release / name, arcname=name.removeprefix("runtime/"), recursive=False)
    return file_digest(destination), json.loads((release / "runtime/provenance.json").read_text())["openhands"], release / launchers[0]


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prefix", required=True, type=Path, help="Existing local test installation directory")
    parser.add_argument("--bubblewrap", type=Path, help="Replace the verified release launcher with a build-host bubblewrap >= 0.13.0")
    parser.add_argument("--output", type=Path, default=ROOT / "dist/dev")
    parser.add_argument("--profile", choices=("dev", "release"), default="dev")
    parser.add_argument("--yes", action="store_true", help="Confirm updating this test deployment")
    args = parser.parse_args(argv)
    if sys.platform != "linux":
        parser.error("Build and update must run on the Linux test machine")
    home = safe_home(args.prefix)
    privilege = [] if os.geteuid() == 0 else ["sudo"]
    # Read only the deployment journal with privilege; build as the invoking user.
    state = json.loads(subprocess.check_output([*privilege, "cat", str(home / "deployment-state.json")], text=True))
    if state.get("home") != str(home) or state.get("current_step") != "complete" or state.get("configuration_update"):
        raise ValueError("A complete owned test deployment is required")
    if set(state.get("units", {})) != {"server", "worker", "hub"}:
        raise ValueError("Developer update currently requires all three services in one local installation")
    release = Path(state["active"]["release"])
    if not release.is_relative_to(home / "releases") or release.resolve() != release:
        raise ValueError("Installed release is outside the owned installation")
    if (Path(state["active"]["generation"]) / "tls").exists():
        raise ValueError("Developer update currently supports the local deployment without TLS")
    print(f"Build current source and update local test deployment: {home}", flush=True)
    if not args.yes and input("Continue [y/N]? ").lower() != "y":
        return
    version = "dev-" + time.strftime("%Y%m%d-%H%M%S") + "-" + uuid.uuid4().hex[:8]
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".uenv-dev-input-", dir=args.output) as temp:
        archive = Path(temp) / "python.tar.gz"
        digest, openhands, bubblewrap = build_inputs(release, archive)
        if args.bubblewrap is not None:
            bubblewrap = args.bubblewrap.resolve(strict=True)
        bundle = build_release.main(["--version", version, "--output", str(args.output), "--profile", args.profile,
            "--deployment", "--python-archive", str(archive), "--python-sha256", digest,
            "--user-manual", str(ROOT / "docs/user"), "--bubblewrap", str(bubblewrap), *(["--with-openhands"] if openhands else [])])
    # Execute the installer from the built artifact, even if source changes again.
    with release_directory(bundle) as candidate:
        command = [*privilege, "env", "UENV_INSTALL_PYTHON=" + sys.executable, "bash", str(candidate / "install.sh"),
                   "--prefix", str(home), "--yes"]
        subprocess.run([*command, "--action", "upgrade", "--bundle", str(candidate)], check=True)
        subprocess.run([*command, "--action", "check"], check=True)
    print("UEnv 开发环境更新检查通过。")
    return bundle


if __name__ == "__main__":
    main()
