param(
    [switch]$Smoke,
    [switch]$Console,
    [switch]$QuietBuild,
    [string]$Python
)
$ErrorActionPreference = 'Stop'
& (Join-Path $PSScriptRoot 'start_gpui_test.ps1') -Smoke:$Smoke -Console:$Console -QuietBuild:$QuietBuild -Python $Python
exit $LASTEXITCODE
