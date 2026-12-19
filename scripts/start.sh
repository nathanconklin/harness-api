#!/usr/bin/env bash
# Foreground WSL entry for start.ps1. Nothing is installed as a login service.
set -euo pipefail
umask 077
source_root="$(cd "$(dirname "$0")/.." && pwd -P)"
base="${HARNESS_HOME:-$HOME/.local/share/harness-api}"
notice=""
qualify=0
while (($#)); do
    case "$1" in
        --qualify) qualify=1; shift; continue ;;
        --root) base="$2" ;;
        --notice) notice="$(wslpath -u "$2")" ;;
        *) echo "Unknown launch argument: $1" >&2; exit 2 ;;
    esac
    shift 2
done
if [[ "$(uname -r)" != *microsoft-standard* || ! -t 0 || ! -t 1 ]]; then
    echo 'Use an interactive terminal on WSL 2. From Windows PowerShell run .\start.ps1.' >&2
    exit 2
fi
if [[ "$base" != /* || "$(realpath -m "$base")" == /mnt/* ]]; then
    echo 'Select an absolute runtime root on the private Linux filesystem.' >&2
    exit 2
fi
if [[ -n "$notice" && (! -d "$notice" || ! -w "$notice") ]]; then
    echo 'The launch status directory must be writable from WSL.' >&2
    exit 2
fi
if ! python3 -c 'import sys, venv; sys.exit(sys.version_info < (3,12))'; then
    echo 'Install Python 3.12 or newer with python3-venv in this WSL distribution.' >&2
    exit 2
fi
admin="$base/runtime/bin/harness-admin"
if [[ ! -x "$admin" || ! -f "$base/harness.yaml" ]] ||
    ! "$base/runtime/bin/python" -I -c 'import harness_api.qualification, harness_api.startup, keyring, tiktoken, pypdf' 2>/dev/null; then
    echo "Installing Harness API and dependencies in $base ..."
    HARNESS_HOME="$base" bash "$source_root/scripts/bootstrap.sh" "$source_root"
fi
if [[ ! -x /usr/bin/bwrap ]] || ! systemctl --user show-environment >/dev/null; then
    echo 'Install bubblewrap and enable systemd with a user manager in WSL. See docs/isolation.md.' >&2
    exit 2
fi
# A temporary unit supplies delegated cgroups for the existing Linux sandbox.
# exec keeps this PID tied to the terminal forwarder. No restart or persistent unit.
exec systemd-run --user --quiet --wait --collect --pty --expand-environment=no \
    --property=Delegate='cpu memory pids' --property=DelegateSubgroup=harness-supervisor \
    --property=KillMode=mixed --property=TimeoutStopSec=90 --property=UMask=0077 \
    --property=NoNewPrivileges=yes --property=PrivateTmp=yes \
    --setenv="WSL_DISTRO_NAME=${WSL_DISTRO_NAME:-}" --setenv="TERM=${TERM:-xterm-256color}" \
    --setenv="TIKTOKEN_CACHE_DIR=$base/private/encodings" --setenv="HARNESS_QUALIFY=$qualify" --setenv="HARNESS_LAUNCHER_PID=$$" --setenv="HARNESS_START_NOTICE=$notice" \
    "$admin" --config "$base/harness.yaml" start
