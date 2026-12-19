#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
python -m ruff check src tests scripts
python -m ruff format --check src tests scripts
python -m pytest "$@"
