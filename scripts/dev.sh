#!/usr/bin/env bash
set -euo pipefail
base="${XDG_DATA_HOME:-$HOME/.local/share}/harness-api"
if [[ "$(uname -s)" == Darwin ]]; then base="$HOME/Library/Application Support/HarnessAPI"; fi
base="${HARNESS_HOME:-$base}"
exec "$base/runtime/bin/harness-admin" --config "${HARNESS_CONFIG:-$base/harness.yaml}" serve "$@"
