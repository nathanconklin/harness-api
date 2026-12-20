#!/usr/bin/env bash
# Keep the current terminal attached to the same launcher used by Windows.
set -euo pipefail
root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
exec /bin/bash "$root/scripts/start.sh" "$@"
