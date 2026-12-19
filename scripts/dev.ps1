param(
    [ValidateSet('wsl2','windows')][string]$ExecutionProfile='wsl2',
    [string]$Distribution='Ubuntu',
    [string]$WslRuntimeRoot,
    [string]$RuntimeRoot=(Join-Path $env:LOCALAPPDATA 'HarnessAPI'),
    [switch]$EnrollLocalBrowser,
    [switch]$Simulate
)
$ErrorActionPreference='Stop'
$serverArgs=@('serve')
if ($Simulate) {$serverArgs+='--simulate'}
if ($EnrollLocalBrowser) {$serverArgs+='--enroll-local-browser'}
Write-Output "Starting Harness API using $ExecutionProfile"
if ($ExecutionProfile -eq 'wsl2') {
    $homePath=(wsl.exe --distribution $Distribution --exec printenv HOME).Trim()
    if ($LASTEXITCODE -ne 0) {throw 'WSL distribution unavailable'}
    if (-not $WslRuntimeRoot) {$WslRuntimeRoot="$homePath/.local/share/harness-api"}
    wsl.exe --distribution $Distribution --exec "$WslRuntimeRoot/runtime/bin/harness-admin" --config "$WslRuntimeRoot/harness.yaml" @serverArgs
} else {
    & "$RuntimeRoot\runtime\Scripts\harness-admin.exe" --config "$RuntimeRoot\harness.yaml" @serverArgs
}
exit $LASTEXITCODE
