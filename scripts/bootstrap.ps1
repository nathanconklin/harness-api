[CmdletBinding()]
param(
    [ValidateSet('auto','wsl2','windows')][string]$ExecutionProfile='auto',
    [string]$Distribution='Ubuntu',
    [string]$ProjectRoot=(Split-Path -Parent $PSScriptRoot),
    [string]$RuntimeRoot=(Join-Path $env:LOCALAPPDATA 'HarnessAPI')
)
$ErrorActionPreference='Stop'
if ($ExecutionProfile -ne 'windows') {
    if (-not (Get-Command wsl.exe -ErrorAction SilentlyContinue)) {
        throw 'WSL unavailable. Use -ExecutionProfile windows for native Windows.'
    }
    $distros=(wsl.exe --list --verbose | Out-String).Replace([string][char]0,'')
    if ($distros -notmatch ("(?m)^\s*\*?\s*"+[regex]::Escape($Distribution)+"\s+.*\s+2\s*$")) {
        throw 'Selected WSL 2 distribution unavailable. Choose it explicitly or select windows.'
    }
    Write-Output "Selected wsl2 ($Distribution)"
    $source=(wsl.exe --distribution $Distribution --exec wslpath -u $ProjectRoot).Trim()
    if ($LASTEXITCODE -ne 0) {throw 'Cannot resolve project path'}
    wsl.exe --distribution $Distribution --exec /bin/bash "$source/scripts/bootstrap.sh" $source
    exit $LASTEXITCODE
}
Write-Output 'Selected native Windows'
py.exe -3 -m venv "$RuntimeRoot\runtime"
if ($LASTEXITCODE -ne 0) {throw 'Python environment creation failed'}
$python="$RuntimeRoot\runtime\Scripts\python.exe"
& $python -m pip install --upgrade $ProjectRoot
if ($LASTEXITCODE -ne 0) {throw 'Installation failed'}
if (-not (Test-Path "$RuntimeRoot\harness.yaml")) {
    $initialize=@'
import sys,pathlib,yaml
source,base=map(pathlib.Path,sys.argv[1:])
data=yaml.safe_load((source/"config/harness.example.yaml").read_text())
data.update(project_root=str(source),execution_profile="windows",runtime_root=str(base/"runtime"),data_root=str(base/"data"),verifier_secret=str(base/"private/verifier"))
with (base/"harness.yaml").open("x") as f:yaml.safe_dump(data,f)
'@
    & $python -c $initialize $ProjectRoot $RuntimeRoot
    if ($LASTEXITCODE -ne 0) {throw 'Configuration initialization failed'}
}
& "$RuntimeRoot\runtime\Scripts\harness-admin.exe" --config "$RuntimeRoot\harness.yaml" doctor
