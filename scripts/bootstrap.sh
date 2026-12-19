#!/usr/bin/env bash
set -euo pipefail
umask 077
source_root="${1:-$(cd "$(dirname "$0")/.." && pwd -P)}"
if [[ "$(uname -s)" == Darwin ]]; then
    default_home="$HOME/Library/Application Support/HarnessAPI"
else
    default_home="${XDG_DATA_HOME:-$HOME/.local/share}/harness-api"
fi
base="${HARNESS_HOME:-$default_home}"
if [[ "$(uname -r)" == *microsoft* ]]; then
    existing="$(realpath -m "$base")"
    while [[ ! -e "$existing" ]]; do existing="$(dirname "$existing")"; done
    case "$(stat -f --format=%T "$existing")" in
        ext2/ext3|xfs|btrfs|tmpfs|overlayfs) ;;
        *) echo "Use Linux storage for HARNESS_HOME" >&2; exit 2 ;;
    esac
fi
python3 -m venv "$base/runtime"
"$base/runtime/bin/python" -m pip install --upgrade "$source_root${HARNESS_EXTRAS:-}"
if [[ ! -e "$base/harness.yaml" ]]; then
    "$base/runtime/bin/python" - "$source_root" "$base" <<'PY'
import sys,pathlib,yaml
source,base=map(pathlib.Path,sys.argv[1:])
data=yaml.safe_load((source/"config/harness.example.yaml").read_text())
data.update(project_root=str(source.resolve()),runtime_root=str(base/"runtime"),data_root=str(base/"data"),verifier_secret=str(base/"private/verifier"))
with (base/"harness.yaml").open("x") as f:yaml.safe_dump(data,f)
PY
fi
"$base/runtime/bin/harness-admin" --config "$base/harness.yaml" doctor
