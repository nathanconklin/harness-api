#!/usr/bin/env bash
# Explicit opt-in. Use the installed, already qualified controller and delegated
# resource limits. Never run setup, start HTTPS or update the pinned assets here.
set -euo pipefail
base="${HARNESS_HOME:-${XDG_DATA_HOME:-$HOME/.local/share}/harness-api}"
if [[ ! -x "$base/runtime/bin/harness-admin" || ! -f "$base/harness.yaml" ]]; then
    echo "Complete ordinary WSL installation and qualification first." >&2
    exit 2
fi
exec systemd-run --user --quiet --wait --collect --pipe --expand-environment=no \
    --property=Delegate='cpu memory pids' --property=DelegateSubgroup=harness-supervisor \
    --property=KillMode=mixed --property=TimeoutStopSec=90 --property=UMask=0077 \
    --property=NoNewPrivileges=yes --property=PrivateTmp=yes \
    --setenv="WSL_DISTRO_NAME=${WSL_DISTRO_NAME:-}" \
    --setenv="TIKTOKEN_CACHE_DIR=$base/private/encodings" \
    "$base/runtime/bin/harness-admin" --config "$base/harness.yaml" qualify-search "$@"
