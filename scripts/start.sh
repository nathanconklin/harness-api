#!/usr/bin/env bash
# Shared WSL 2 foreground launcher. Windows supplies a notice path only for -NewWindow.
set -euo pipefail
umask 077
source_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)"
base="${HARNESS_HOME:-$HOME/.local/share/harness-api}"
notice=""
qualify=0
usage() {
    cat <<'USAGE'
Usage: ./start.sh [--root /absolute/linux/path] [--qualify]
Run in an interactive WSL 2 terminal. The default installation is
~/.local/share/harness-api, or HARNESS_HOME if set.
The first dashboard owns the API. Additional dashboards attach to it.
Use --qualify with the app stopped to repeat guided live checks.
USAGE
}
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --qualify) qualify=1 ;;
        --root|--notice)
            if [[ -z "${2:-}" || "$2" == --* ]]; then
                echo "Missing path for $1" >&2
                exit 2
            fi
            if [[ "$1" == --root ]]; then base="$2"; else notice="$(wslpath -u "$2")"; fi
            shift ;;
        *) echo "Unknown launch argument: $1" >&2; usage >&2; exit 2 ;;
    esac
    shift
done
kernel="$(uname -r)"
if [[ "${kernel,,}" != *microsoft-standard* && "${kernel,,}" != *microsoft*wsl2* ]]; then
    echo 'Open a WSL 2 terminal and run ./start.sh, or run .\start.ps1 from Windows PowerShell.' >&2
    exit 2
fi
if [[ ! -t 0 || ! -t 1 ]]; then
    echo 'The dashboard needs an interactive terminal. Run ./start.sh in WSL 2 or .\start.ps1 in PowerShell.' >&2
    exit 2
fi
if [[ "$base" != /* || "$(realpath -m -- "$base")/" == /mnt/* ]]; then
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
if ! command -v flock >/dev/null || [[ ! -x /usr/bin/bwrap ]]; then
    echo 'Install util-linux and bubblewrap in this WSL distribution. See docs/isolation.md.' >&2
    exit 2
fi
if ! command -v systemd-run >/dev/null || ! systemctl --user show-environment >/dev/null; then
    echo 'Cannot reach the systemd user manager. Check systemctl --user status in your WSL terminal. See docs/operations.md.' >&2
    exit 2
fi
admin="$base/runtime/bin/harness-admin"
# Serialize first installation before either shell can inspect a half-written venv.
mkdir -p -- "$base"
if [[ ! -O "$base" || -L "$base" || "$(stat -c %a -- "$base")" != 700 ]]; then
    echo 'Use a private Linux directory owned by this account with mode 0700.' >&2
    exit 2
fi
(
    flock -x 9
    if [[ ! -x "$admin" || ! -f "$base/harness.yaml" ]] ||
        ! "$base/runtime/bin/python" -I -c 'from harness_api.startup import attach; import keyring, tiktoken, pypdf' 2>/dev/null; then
        echo "Installing Harness API and dependencies in $base ..."
        HARNESS_HOME="$base" bash "$source_root/scripts/bootstrap.sh" "$source_root"
    fi
) 9<"$base"
# A temporary unit supplies delegated cgroups for the existing Linux sandbox.
# exec keeps this PID tied to the terminal forwarder. No restart or persistent unit.
exec systemd-run --user --quiet --wait --collect --pty --expand-environment=no \
    --property=Delegate='cpu memory pids' --property=DelegateSubgroup=harness-supervisor \
    --property=KillMode=mixed --property=TimeoutStopSec=90 --property=UMask=0077 \
    --property=NoNewPrivileges=yes --property=PrivateTmp=yes \
    --setenv="WSL_DISTRO_NAME=${WSL_DISTRO_NAME:-}" --setenv="TERM=${TERM:-xterm-256color}" \
    --setenv="TIKTOKEN_CACHE_DIR=$base/private/encodings" --setenv="HARNESS_QUALIFY=$qualify" \
    --setenv="HARNESS_LAUNCHER_PID=$$" --setenv="HARNESS_START_NOTICE=$notice" \
    "$admin" --config "$base/harness.yaml" start
