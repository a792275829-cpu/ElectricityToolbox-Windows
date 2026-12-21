param(
    [switch]$Smoke,
    [switch]$Console,
    [string]$Python
)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'start_gpui_test.ps1') -Smoke:$Smoke -Console:$Console -Python $Python
exit $LASTEXITCODE
