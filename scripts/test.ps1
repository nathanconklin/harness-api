$ErrorActionPreference='Stop'
Set-Location (Split-Path -Parent $PSScriptRoot)
python -m ruff check src tests scripts
if ($LASTEXITCODE -ne 0) {exit $LASTEXITCODE}
python -m ruff format --check src tests scripts
if ($LASTEXITCODE -ne 0) {exit $LASTEXITCODE}
python -m pytest @args
exit $LASTEXITCODE
