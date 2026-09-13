#!/usr/bin/env bash
set -euo pipefail
UENV_INSTALLER_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
exec "${UENV_INSTALL_PYTHON:-python3}" "$UENV_INSTALLER_ROOT/scripts/install_release.py" "$@"
