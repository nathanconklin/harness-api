[CmdletBinding()]
param(
    [string]$Distribution = 'Ubuntu',
    [string]$WslRuntimeRoot,
    [switch]$NewWindow,
    [switch]$Qualify,
    [switch]$QualifyImage,
    [switch]$UpgradeCodex,
    [switch]$RollbackCodex,
    [Parameter(DontShow)][guid]$LaunchId = [guid]::Empty
)
$ErrorActionPreference = 'Stop'
if (([int]$Qualify.IsPresent + [int]$QualifyImage.IsPresent + [int]$UpgradeCodex.IsPresent + [int]$RollbackCodex.IsPresent) -gt 1) { throw 'Choose one qualification mode.' }
if ($NewWindow) {
    # Give Codex callers a visible terminal. Only progress words cross this boundary.
    if ($Distribution.Contains('"') -or ($WslRuntimeRoot -and $WslRuntimeRoot.Contains('"'))) {
        throw 'Use a WSL distribution and runtime path without double quotes.'
    }
    $id = [guid]::NewGuid()
    $notice = Join-Path ([IO.Path]::GetTempPath()) "harness-$id.status"
    $arguments = "-NoProfile -File `"$PSCommandPath`" -LaunchId $id -Distribution `"$Distribution`""
    if ($Qualify) { $arguments += " -Qualify" }
    if ($QualifyImage) { $arguments += " -QualifyImage" }
    if ($UpgradeCodex) { $arguments += " -UpgradeCodex" }
    if ($RollbackCodex) { $arguments += " -RollbackCodex" }
    if ($WslRuntimeRoot) { $arguments += " -WslRuntimeRoot `"$WslRuntimeRoot`"" }
    try {
        [void][IO.Directory]::CreateDirectory($notice)
        $window = Start-Process -FilePath 'powershell.exe' -ArgumentList $arguments -PassThru
        $prompted = $false
        while ($true) {
            if ($QualifyImage -and (Test-Path -LiteralPath (Join-Path $notice 'qualified'))) {
                Write-Output 'Image generation qualified. Run .\start.ps1 to start Harness API.'
                return
            }
            if ($window.HasExited) { break }
            if (Test-Path -LiteralPath (Join-Path $notice 'ready')) {
                Write-Output 'Live Codex passed. Harness API and the dashboard are ready in the new window.'
                return
            }
            if (Test-Path -LiteralPath (Join-Path $notice 'attached')) {
                Write-Output 'Attached to the running Harness API. Q closes only this extra dashboard.'
                return
            }
            if (-not $prompted -and (Test-Path -LiteralPath (Join-Path $notice 'setup'))) {
                Write-Output 'Complete setup in the new window. Keep credentials there.'
                $prompted = $true
            }
            if (Test-Path -LiteralPath (Join-Path $notice 'failed')) { break }
            Start-Sleep -Milliseconds 300
        }
        throw 'Harness API did not become ready. Check the dashboard window for instructions.'
    } finally {
        foreach ($state in 'ready','attached','setup','failed','qualified') {
            Remove-Item -LiteralPath (Join-Path $notice $state) -Force -ErrorAction SilentlyContinue
        }
        Remove-Item -LiteralPath $notice -ErrorAction SilentlyContinue
    }
}

$notice = $null
try {
    $launch = @('--distribution', $Distribution, '--cd', $PSScriptRoot, '--exec', '/bin/bash', './start.sh')
    if ($Qualify) { $launch += "--qualify" }
    if ($QualifyImage) { $launch += "--qualify-image" }
    if ($UpgradeCodex) { $launch += "--upgrade-codex" }
    if ($RollbackCodex) { $launch += "--rollback-codex" }
    if ($WslRuntimeRoot) { $launch += @('--root', $WslRuntimeRoot) }
    if ($LaunchId -ne [guid]::Empty) {
        $notice = Join-Path ([IO.Path]::GetTempPath()) "harness-$LaunchId.status"
        $launch += @('--notice', $notice)
    }
    if ($QualifyImage) {
        Write-Output "Checking image generation only in WSL 2 ($Distribution)."
    } else {
        Write-Output "Opening Harness API in WSL 2 ($Distribution). The first terminal controls shutdown."
    }
    & wsl.exe @launch
    if ($LASTEXITCODE -ne 0) { throw 'Startup or shutdown failed. Review the message above and docs/operations.md.' }
} catch {
    if ($notice -and (Test-Path -LiteralPath $notice)) {
        [IO.File]::WriteAllText((Join-Path $notice 'failed'), '')
        Write-Host $_.Exception.Message
        [void](Read-Host 'Press Enter to close')
    }
    throw
}
