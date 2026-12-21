param([switch]$Source)
$ErrorActionPreference = 'Stop'
$root = $PSScriptRoot
Set-Location -LiteralPath $root
$gpuiRelease = Join-Path $root 'desktop/gpui/target/release/toolbox-gpui.exe'
$desktop = Join-Path $root 'desktop/src-tauri/target/release/electricity-toolbox.exe'
if (-not $Source -and (Test-Path -LiteralPath $desktop) -and (Test-Path -LiteralPath (Join-Path $root 'desktop/src-tauri/target/release/payload/manifest.json'))) {
    Start-Process -FilePath $desktop -WorkingDirectory $root -WindowStyle Hidden
    exit
}
if (-not $Source -and (Test-Path -LiteralPath $gpuiRelease)) {
    & (Join-Path $root 'start_gpui_test.ps1') -Release
    exit $LASTEXITCODE
}
& (Join-Path $root 'start_gpui_test.ps1')
exit $LASTEXITCODE
