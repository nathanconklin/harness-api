param([string]$Distribution='Ubuntu',[string]$ProjectRoot=(Split-Path -Parent $PSScriptRoot))
$ErrorActionPreference='Stop'
$linuxRoot=(wsl.exe --distribution $Distribution --exec wslpath -u $ProjectRoot).Trim()
if ($LASTEXITCODE -ne 0) {throw 'Distribution or source unavailable'}
$linuxHome=(wsl.exe --distribution $Distribution --exec printenv HOME).Trim()
$python="$linuxHome/.local/share/harness-api/runtime/bin/python"
wsl.exe --distribution $Distribution --cd $linuxRoot --exec $python -m pytest --junitxml=/tmp/harness-wsl-offline.xml
if ($LASTEXITCODE -ne 0) {throw 'Offline WSL contracts failed'}
wsl.exe --distribution $Distribution --cd $linuxRoot --exec $python scripts/check-isolation.py
if ($LASTEXITCODE -ne 0) {throw 'WSL isolation is not qualified'}
