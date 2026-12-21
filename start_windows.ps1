param([switch]$Source)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location -LiteralPath $root
$gpuiRelease = Join-Path $root 'desktop/gpui/target/release/toolbox-gpui.exe'
if (-not $Source -and (Test-Path -LiteralPath $gpuiRelease)) {
    & (Join-Path $root 'start_gpui_test.ps1') -Release
    exit $LASTEXITCODE
}
& (Join-Path $root 'start_gpui_test.ps1')
exit $LASTEXITCODE
