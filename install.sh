#!/usr/bin/env bash
set -euo pipefail
UENV_INSTALLER_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# Full releases carry the same interpreter used to install their platform wheels.
# Source/program-only entry points retain the explicit interpreter override.
if [[ -x "$UENV_INSTALLER_ROOT/runtime/python/bin/python3" ]]; then
    UENV_INSTALLER_PYTHON="$UENV_INSTALLER_ROOT/runtime/python/bin/python3"
elif [[ -f "$UENV_INSTALLER_ROOT/deployment.json" ]]; then
    echo "Incomplete deployment release: bundled Python is missing; download the complete installation package." >&2
    exit 1
else
    UENV_INSTALLER_PYTHON="${UENV_INSTALL_PYTHON:-python3}"
fi
exec "$UENV_INSTALLER_PYTHON" -E -s -B "$UENV_INSTALLER_ROOT/scripts/deploy_local.py" "$@"
