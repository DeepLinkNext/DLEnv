#!/usr/bin/env bash
set -euo pipefail
UENV_INSTALLER_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${UENV_INSTALL_PYTHON:-python3}" -B "$UENV_INSTALLER_ROOT/scripts/deploy_local.py" "$@"
