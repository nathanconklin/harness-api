param(
    [string]$Distribution='Ubuntu',
    [string]$ProjectRoot=(Split-Path -Parent $PSScriptRoot),
    [switch]$Dashboard,
    [switch]$Launcher,
    [ValidateRange(1,65535)][int]$DashboardPort=9443
)
$ErrorActionPreference='Stop'
if ($Launcher) {
    Write-Output 'This check uses one live Codex request. Leave the new terminal open during HTTPS checks.'
    & (Join-Path $ProjectRoot 'start.ps1') -Distribution $Distribution -NewWindow
}
if ($Dashboard -or $Launcher) {
    $origin = if ($DashboardPort -eq 443) { 'https://localhost' } else { "https://localhost:$DashboardPort" }
    $page = Invoke-WebRequest -UseBasicParsing -Uri "$origin/dashboard" -MaximumRedirection 0 -TimeoutSec 10
    if ($page.StatusCode -ne 200 -or $page.Content -notmatch 'id="trust"') {
        throw 'Update the Harness API installation and verify the dashboard URL.'
    }
    $status = Invoke-RestMethod -Method Post -Uri "$origin/dashboard/local/status" -MaximumRedirection 0 `
        -Headers @{Origin=$origin} -ContentType 'application/json' -Body '{}' -TimeoutSec 10
    if ($status.enrollment -isnot [bool]) {throw 'Local access check failed.'}
    Write-Output "Windows reached the local dashboard over HTTPS. Enrollment open = $($status.enrollment)"
    if ($Launcher) {
        $headers = @{ Origin=$origin; 'X-Harness-Local-Dashboard'='1' }
        $session = Invoke-RestMethod -Uri "$origin/dashboard/session" -MaximumRedirection 0 `
            -Headers $headers -TimeoutSec 10
        if ($session.mode -ne 'launcher' -or -not $session.csrf) {throw 'Local launcher access failed.'}
        $snapshot = Invoke-RestMethod -Uri "$origin/v1/harness/dashboard" -MaximumRedirection 0 `
            -Headers $headers -TimeoutSec 10
        if ($null -eq $snapshot.counts) {throw 'Local dashboard read failed.'}
        Write-Output 'Windows opened the launcher dashboard without a device key or pairing code.'
        [void](Read-Host 'Quit the dashboard with Q or close its window, then press Enter here')
        $check = @'
import fcntl, pathlib, socket, sys, time
lock = pathlib.Path.home() / '.local/share/harness-api/data/supervisor.lock'
for _ in range(90):
    try:
        with lock.open('rb') as stream:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with socket.socket() as client:
                if client.connect_ex(('127.0.0.1', int(sys.argv[1]))) != 0:
                    sys.exit(0)
    except BlockingIOError:
        pass
    time.sleep(1)
sys.exit('The supervisor lock or HTTPS port is still in use.')
'@
        wsl.exe --distribution $Distribution --exec python3 -c $check $DashboardPort
        if ($LASTEXITCODE -ne 0) {throw 'Launcher shutdown check failed.'}
        Write-Output 'The dashboard, API listener and database supervisor have stopped.'
    } else {
        Start-Process "$origin/dashboard"
    }
    return
}
$linuxRoot=(wsl.exe --distribution $Distribution --exec wslpath -u $ProjectRoot).Trim()
if ($LASTEXITCODE -ne 0) {throw 'Distribution or source unavailable'}
$linuxHome=(wsl.exe --distribution $Distribution --exec printenv HOME).Trim()
$python="$linuxHome/.local/share/harness-api/runtime/bin/python"
wsl.exe --distribution $Distribution --cd $linuxRoot --exec $python -m pytest --junitxml=/tmp/harness-wsl-offline.xml
if ($LASTEXITCODE -ne 0) {throw 'Offline WSL contracts failed'}
wsl.exe --distribution $Distribution --cd $linuxRoot --exec $python scripts/check-isolation.py
if ($LASTEXITCODE -ne 0) {throw 'WSL isolation is not qualified'}
