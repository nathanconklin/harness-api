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
Usage: ./start.sh [--root /absolute/linux/path] [--qualify | --qualify-image | --upgrade-codex | --rollback-codex]
Run in an interactive WSL 2 terminal. The default installation is
~/.local/share/harness-api, or HARNESS_HOME if set.
The first dashboard owns the API. Additional dashboards attach to it.
Use --qualify with the app stopped to repeat guided live checks.
Use --qualify-image with the app stopped to check image generation only and exit.
Use --upgrade-codex to test the installed Codex and switch only after dashboard readiness.
Use --rollback-codex to recheck and start the previous approved Codex.
USAGE
}
while (($#)); do
    case "$1" in
        --help|-h) usage; exit 0 ;;
        --qualify|--qualify-image|--upgrade-codex|--rollback-codex)
            if [[ "$qualify" != 0 ]]; then
                echo 'Choose one qualification mode.' >&2
                exit 2
            fi
            case "$1" in
                --qualify) qualify=1 ;;
                --qualify-image) qualify=image ;;
                --upgrade-codex) qualify=upgrade ;;
                --rollback-codex) qualify=rollback ;;
            esac ;;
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
    # Keep the controller, adapters and both dashboards in sync. Leave
    # private settings and reviewed pins intact.
    if [[ ! -x "$admin" || ! -f "$base/harness.yaml" ]] ||
        ! cmp -s "$source_root/scripts/provider-proxy.py" "$base/runtime/share/harness-api/provider-proxy.py" ||
        ! cmp -s "$source_root/scripts/codex-cli-linux.py" "$base/runtime/share/harness-api/codex-cli-linux.py" ||
        ! cmp -s "$source_root/config/harness.example.yaml" "$base/runtime/share/harness-api/harness.example.yaml" ||
        ! "$base/runtime/bin/python" -I -c '
import sys
from pathlib import Path
import harness_api
from harness_api.startup import attach
import keyring, tiktoken, pypdf
source = Path(sys.argv[1])
installed = Path(harness_api.__file__).parent
for name in (
    "adapters/__init__.py", "adapters/codex_app_server.py", "adapters/steering.py", "adapters/rpc.py",
    "adapters/public_reasoning.py", "services/activity.py", "services/text_stream.py",
    "services/revisions.py", "services/steering.py", "services/goals.py", "services/planning.py", "services/sessions.py",
    "services/observations.py", "services/command_display.py",
    "search/__init__.py", "search/models.py", "search/normalize.py", "search/policy.py",
    "search/registry.py", "search/evidence.py", "search/native.py", "search/qualification.py",
    "platforms/process.py", "platforms/linux.py", "services/files.py", "services/monitor.py",
    "services/portable.py", "common.py", "config.py", "backup.py", "adapters/mock.py",
    "adapters/cli.py", "adapters/probe.py", "adapters/tools.py",
    "adapters/images.py", "adapters/context.py", "adapters/diagnostics.py", "qualification.py", "routing.py",
    "client.py", "terminal.py", "startup.py", "startup_setup.py", "codex_upgrade.py", "cli.py",
    "app.py", "application_key.py", "security.py", "storage.py",
    "api/dashboard.py", "api/resources.py", "api/inference.py", "services/local_dashboard.py", "services/runs.py",
    "web/index.html", "web/dashboard.js", "web/dashboard.css",
):
    if (installed / name).read_bytes() != (source / name).read_bytes():
        sys.exit(1)
' "$source_root/src/harness_api" 2>/dev/null; then
        if [[ -d "$base/private" ]]; then
            exec 8<"$base/private"
            if ! flock -n -x 8; then
                echo 'Stop the running Harness API session before updating the installation.' >&2
                exit 2
            fi
        fi
        echo "Installing Harness API and dependencies in $base ..."
        HARNESS_HOME="$base" bash "$source_root/scripts/bootstrap.sh" "$source_root"
    fi
) 9<"$base"
# A temporary unit supplies delegated cgroups for the existing Linux sandbox.
# exec keeps this PID tied to the terminal forwarder. No restart or persistent unit.
installed_codex="$(type -P codex || true)"
exec systemd-run --user --quiet --wait --collect --pty --expand-environment=no \
    --property=Delegate='cpu memory pids' --property=DelegateSubgroup=harness-supervisor \
    --property=KillMode=mixed --property=TimeoutStopSec=90 --property=UMask=0077 \
    --property=NoNewPrivileges=yes --property=PrivateTmp=yes \
    --setenv="WSL_DISTRO_NAME=${WSL_DISTRO_NAME:-}" --setenv="TERM=${TERM:-xterm-256color}" \
    --setenv="HARNESS_INSTALLED_CODEX=$installed_codex" \
    --setenv="TIKTOKEN_CACHE_DIR=$base/private/encodings" --setenv="HARNESS_QUALIFY=$qualify" \
    --setenv="HARNESS_LAUNCHER_PID=$$" --setenv="HARNESS_START_NOTICE=$notice" \
    "$admin" --config "$base/harness.yaml" start
