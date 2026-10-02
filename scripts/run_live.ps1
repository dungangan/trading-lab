# Daily live paper run. Meant for Windows Task Scheduler, once per night after
# 18:00 New York time (01:00 Turkey time). A missed night is harmless: the next
# run appends every day it missed. Output is appended to data\live\logs\.
# Not "Stop": Windows PowerShell 5.1 turns any stderr line of a native program
# into an error record; the exit code below is the real success signal.
$ErrorActionPreference = "Continue"
$repo = Split-Path -Parent $PSScriptRoot
Set-Location $repo
$env:Path = "$env:USERPROFILE\.local\bin;$env:Path"
$logDir = Join-Path $repo "data\live\logs"
New-Item -ItemType Directory -Force $logDir | Out-Null
$log = Join-Path $logDir ("{0:yyyy-MM-dd}.log" -f (Get-Date))

$cliArgs = @("run", "python", "-m", "trading_lab", "live")
if (-not (Test-Path (Join-Path $repo "data\live\meta.json"))) {
    $cliArgs += @("--paper-start", "2026-10-02")
}
"=== $(Get-Date -Format o)" | Out-File -Append -Encoding utf8 $log
& uv @cliArgs 2>&1 | Out-File -Append -Encoding utf8 $log
"exit code $LASTEXITCODE" | Out-File -Append -Encoding utf8 $log
exit $LASTEXITCODE
