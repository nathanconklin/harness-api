# No live account or WSL distribution is used in this Windows check.
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$entry = Join-Path $root 'start.ps1'
$tokens = $null
$parseErrors = $null
[void][System.Management.Automation.Language.Parser]::ParseFile(
    (Join-Path $root 'scripts/wsl-acceptance.ps1'), [ref]$tokens, [ref]$parseErrors)
if ($parseErrors) { throw $parseErrors[0] }

$capture = @{}
function wsl.exe {
    $capture.forwarded = @($args)
    $global:LASTEXITCODE = 0
}
& $entry -Distribution 'Test Distro' -WslRuntimeRoot '/home/test user/private' -Qualify
$expected = @('--distribution','Test Distro','--cd',$root,'--exec','/bin/bash','./start.sh',
    '--qualify','--root','/home/test user/private')
if (($capture.forwarded -join '|') -ne ($expected -join '|')) { throw 'Unexpected WSL startup arguments.' }

function Start-Process {
    param($FilePath,$ArgumentList,[switch]$PassThru)
    if ($FilePath -ne 'powershell.exe' -or $ArgumentList -notmatch '-LaunchId ([a-f0-9-]{36})') {
        throw 'Expected a new PowerShell dashboard window.'
    }
    $capture.notice = Join-Path ([IO.Path]::GetTempPath()) "harness-$($Matches[1]).status"
    [IO.File]::WriteAllText((Join-Path $capture.notice $capture.state), '')
    return [pscustomobject]@{ HasExited = $false }
}
function Start-Sleep { throw 'Launcher did not recognize the readiness marker.' }
foreach ($state in 'ready','attached') {
    $capture.state = $state
    $result = & $entry -NewWindow
    if (($state -eq 'attached') -ne ($result -match '^Attached')) { throw 'Unexpected dashboard mode.' }
    if (Test-Path -LiteralPath $capture.notice) { throw 'Launch status directory was left behind.' }
}
