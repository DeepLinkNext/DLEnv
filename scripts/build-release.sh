#!/usr/bin/env bash
set -euo pipefail
UENV_SOURCE_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec "${UENV_BUILD_PYTHON:-python3}" "$UENV_SOURCE_ROOT/scripts/build_release.py" "$@"
